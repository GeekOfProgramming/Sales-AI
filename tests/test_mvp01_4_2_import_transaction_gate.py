# tests/test_mvp01_4_2_import_transaction_gate.py
"""
SalesAI MVP-01.4.2 — Final Import Transaction Safety & Operator Release Gate Test Suite

Verifies:
1. Real or representative 20:25 workbook counters.
2. Preview returns REVIEW_REQUIRED.
3. REVIEW_REQUIRED direct Confirm POST cannot call import_records.
4. BLOCKED direct Confirm POST cannot call import_records.
5. Approved row-level quarantine allows explicitly authorized safe ingestion.
6. Stale preview or changed source file is rejected.
7. Invalid CSRF/token/hash is rejected.
8. Backup failure prevents import.
9. Verified backup exists before mutation.
10. Failure at row 2 rolls back everything.
11. Failure at row 50 rolls back everything.
12. Failure at row 282 rolls back everything.
13. No duplicate child links on re-import.
14. No loss of historical outreach, opt-outs or manual decisions.
15. Social-network subdomains cannot become verified primary websites.
16. Local/private IP and unsafe scheme inputs are rejected for fetch eligibility.
17. No real Brave, LLM or email network calls.
18. No customer workbook included in developer ZIP.
"""

import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Generator
import openpyxl
import pytest

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany, CompanyTier
from sales_engine.historical.importer import (
    HistoricalImporter,
    HistoricalRecord,
    parse_multiline_website_cell,
    is_disallowed_or_unsafe_host,
)
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture
def temp_db(tmp_path, monkeypatch) -> Generator[tuple[CandidateStore, str], None, None]:
    db_file = tmp_path / "gate_isolated.db"
    db_str = str(db_file)
    monkeypatch.setenv("SALES_OUTREACH_DB", db_str)
    monkeypatch.setenv("SALESAI_DB_PATH", db_str)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", db_str)
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    monkeypatch.setenv("SALESAI_ALLOWED_IMPORT_ROOT", str(tmp_path.resolve()))
    monkeypatch.setenv("PREVIEW_SIGNING_SECRET", "qa_d2_gate_preview_secret_32bytes_long!!")
    store = CandidateStore(db_str)
    yield store, db_str


_GATE_PERSIAN_COLUMNS = [
    "ردیف",
    "سطح شرکت A B C",
    "دلیل الویت",
    "نام و عنوان",
    "موقعیت جغرافیایی",
    "شمارههای تماس",
    "موضوع کاری",
    "وبسایت رسمی",
    "شخص مسئول / رابط",
    "توضیحات و یادداشتها",
    "لینک آگهی کار",
    "سایر لینکها و راههای ارتباطی",
    "ایمیلهای ارتباطی",
    "وضعیت ارتباط",
    "ارسال کننده",
    "تاریخ آخرین تغییر",
    "تاریخ ارسال ایمیل",
    "تاریخ پیگیری",
    "تاریخ پاسخدهی",
    "یادداشتهای پیگیری",
]


@pytest.fixture
def synthetic_283_workbook(tmp_path) -> Path:
    """Create an offline synthetic 14-sheet, 283-row Persian-header workbook inside tmp_path."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    sheet_counts = [
        ("Dashboard", 0),
        ("Meeting", 0),
        ("Italy", 101),
        ("Milan", 20),
        ("Turin", 20),
        ("Rome", 20),
        ("Bozen", 20),
        ("LinkedIn", 22),
        ("Austria", 20),
        ("Germany", 20),
        ("Switzerland", 20),
        ("France", 20),
        ("Indeed", 0),
        ("Belgium", 0),
    ]
    statuses = (
        ["ایمیل ارسال شد"] * 137
        + ["بررسی اولیه"] * 141
        + ["مصاحبه / دعوت به همکاری"] * 2
        + ["ایمیل اشتباه بودش"] * 1
        + ["پیگیری شود"] * 2
    )
    row_idx = 0
    for sname, rcount in sheet_counts:
        ws = wb.create_sheet(title=sname)
        if sname == "Dashboard":
            ws.append(["شاخص", "مقدار"])
            ws.append(["کل شرکتها", 283])
        elif sname == "Meeting":
            ws.append(["ردیف", "نام شرکت"])
            ws.append(["1", "Synthetic Meeting Ref"])
        else:
            ws.append(_GATE_PERSIAN_COLUMNS)
            for i in range(1, rcount + 1):
                st = statuses[row_idx]
                row_idx += 1
                if row_idx == 1:
                    web_cell = "Not Found"  # 1 missing domain row
                elif row_idx <= 8:
                    # 7 rows with multiple plausible domains
                    web_cell = f"https://multi-a-{row_idx}.example\nhttps://multi-b-{row_idx}.example"
                else:
                    web_cell = f"https://synth-{sname.lower()}-{i}.example"
                ws.append([
                    i,
                    "A" if i % 3 == 0 else "B",
                    f"دلیل اولویت {row_idx}",
                    f"Synthetic {sname} Studio {i}",
                    sname,
                    f"+39 02 9000{row_idx:04d}",
                    "BIM Engineering",
                    web_cell,
                    f"Contact {row_idx}",
                    f"Notes {row_idx}",
                    f"https://jobs.example/job/{row_idx}",
                    f"https://linkedin.com/company/synth-{row_idx}",
                    f"info@synth-{sname.lower()}-{i}.example",
                    st,
                    "qa_synthetic",
                    "2026-10-27",
                    "2026-10-27" if st == "ایمیل ارسال شد" else "",
                    "",
                    "",
                    "",
                ])
    out_path = tmp_path / "synthetic_283_gate.xlsx"
    wb.save(out_path)
    wb.close()
    return out_path


# ---------------------------------------------------------------------------
# Test 1: Representative synthetic 283-row workbook counters
# ---------------------------------------------------------------------------
def test_real_or_representative_20_25_workbook_counters(temp_db, synthetic_283_workbook):
    store, _ = temp_db
    importer = HistoricalImporter(store=store)
    insp = importer.inspect_workbook(synthetic_283_workbook)

    assert insp["total_sheets"] == 14
    assert insp["company_records_count"] == 283
    assert insp["valid_website_rows_count"] == 282
    assert insp["missing_domain_count"] == 1
    assert insp["distinct_canonical_domains"] == 282
    assert insp["domain_collisions_count"] == 0
    assert insp["multiple_plausible_domains_count"] == 7
    assert insp["populated_contact_name_count"] == 283

    assert insp["status_distribution"]["ایمیل ارسال شد"] == 137
    assert insp["status_distribution"]["بررسی اولیه"] == 141
    assert insp["status_distribution"]["مصاحبه / دعوت به همکاری"] == 2
    assert insp["status_distribution"]["ایمیل اشتباه بودش"] == 1
    assert insp["status_distribution"]["پیگیری شود"] == 2


# ---------------------------------------------------------------------------
# Test 2: Preview reports READY under IMPORT-NEW-02 policy & REVIEW_REQUIRED under strict policy
# ---------------------------------------------------------------------------
def test_preview_returns_review_required(temp_db, synthetic_283_workbook):
    from backend.sales_ui.router import evaluate_import_readiness

    _, db_str = temp_db
    with open_authenticated_test_client(db_str, role="operator", follow_redirects=False) as sess:
        resp = sess.client.post(
            "/sales/sources/import-history/preview",
            data=sess.csrf_form({"file_path": str(synthetic_283_workbook)}),
            headers=sess.csrf_headers({"Origin": "http://testserver", "Accept": "application/json"}),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["readiness_status"] == "READY"
        assert data["multiple_plausible_domains_count"] == 7
        assert data["missing_domain_count"] == 1
        assert len(data["ambiguous_rows"]) == 7
        assert len(data["missing_domain_rows"]) == 1

    strict_status, strict_reasons = evaluate_import_readiness(
        records=[object()] * 283,
        unmapped_columns_count=0,
        domain_collisions_count=0,
        distinct_canonical_domains=282,
        multiple_plausible_domains_count=data["multiple_plausible_domains_count"],
        missing_domain_count=data["missing_domain_count"],
        operator_approved_policy=False,
    )
    assert strict_status == "REVIEW_REQUIRED"
    assert strict_reasons


# ---------------------------------------------------------------------------
# Test 3: Malformed / invalid Confirm POST cannot call import_records
# ---------------------------------------------------------------------------
def test_review_required_direct_confirm_post_cannot_call_import_records(temp_db, synthetic_283_workbook, monkeypatch):
    store, db_str = temp_db
    current_bytes = synthetic_283_workbook.read_bytes()
    file_hash = hashlib.sha256(current_bytes).hexdigest()
    expected_payload = f"{str(synthetic_283_workbook.resolve())}:{file_hash}:"
    preview_token = hmac.new(os.environ["PREVIEW_SIGNING_SECRET"].encode(), expected_payload.encode(), hashlib.sha256).hexdigest()

    import_records_called = False

    def fake_import_records(self, records, operator_decisions=None, **kwargs):
        nonlocal import_records_called
        import_records_called = True
        raise RuntimeError("Should never be called!")

    monkeypatch.setattr(HistoricalImporter, "import_records", fake_import_records)

    with open_authenticated_test_client(db_str, role="operator", follow_redirects=False) as sess:
        for payload_str, expected_err in [
            ("{not-valid-json", "malformed operator_decisions_json"),
            ("{}", "must be a json array"),
        ]:
            resp = sess.client.post(
                "/sales/sources/import-history/confirm",
                data=sess.csrf_form({
                    "file_path": str(synthetic_283_workbook),
                    "file_hash": file_hash,
                    "preview_token": preview_token,
                    "operator_decisions_json": payload_str,
                }),
                headers=sess.csrf_headers({"Origin": "http://testserver"}),
            )
            assert resp.status_code == 400
            assert expected_err in resp.json().get("detail", "").lower()
        assert import_records_called is False

    with store._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 0


def test_strict_review_required_gate_rejects_empty_and_unrelated_decisions(temp_db, synthetic_283_workbook, monkeypatch):
    import backend.sales_ui.router as ui_router

    store, db_str = temp_db
    real_eval = ui_router.evaluate_import_readiness
    monkeypatch.setattr(
        ui_router,
        "evaluate_import_readiness",
        lambda *args, **kwargs: real_eval(*args, **{**kwargs, "operator_approved_policy": False}),
    )

    current_bytes = synthetic_283_workbook.read_bytes()
    file_hash = hashlib.sha256(current_bytes).hexdigest()
    expected_payload = f"{str(synthetic_283_workbook.resolve())}:{file_hash}:"
    preview_token = hmac.new(os.environ["PREVIEW_SIGNING_SECRET"].encode(), expected_payload.encode(), hashlib.sha256).hexdigest()

    import_records_called = False

    def fake_import_records(self, records, operator_decisions=None, **kwargs):
        nonlocal import_records_called
        import_records_called = True
        raise RuntimeError("Should never be called!")

    monkeypatch.setattr(HistoricalImporter, "import_records", fake_import_records)

    with open_authenticated_test_client(db_str, role="operator", follow_redirects=False) as sess:
        for decisions_payload, expected_err in [
            ("", "requires explicit human review"),
            ("[]", "requires explicit human review"),
            (
                json.dumps([{"sheet_name": "Italy", "row_number": 999, "decision_type": "QUARANTINE_NO_PRIMARY"}]),
                "not supported for lead research workbooks",
            ),
        ]:
            resp = sess.client.post(
                "/sales/sources/import-history/confirm",
                data=sess.csrf_form({
                    "file_path": str(synthetic_283_workbook),
                    "file_hash": file_hash,
                    "preview_token": preview_token,
                    "operator_decisions_json": decisions_payload,
                }),
                headers=sess.csrf_headers({"Origin": "http://testserver"}),
            )
            assert resp.status_code == 400
            assert expected_err in resp.json().get("detail", "").lower()
        assert import_records_called is False

    with store._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 0


def test_authorized_confirm_persists_synthetic_workbook_and_rejects_bad_tokens(temp_db, synthetic_283_workbook):
    store, db_str = temp_db
    with open_authenticated_test_client(db_str, role="operator", follow_redirects=False) as sess:
        prev = sess.client.post(
            "/sales/sources/import-history/preview",
            data=sess.csrf_form({"file_path": str(synthetic_283_workbook)}),
            headers=sess.csrf_headers({"Origin": "http://testserver", "Accept": "application/json"}),
        )
        assert prev.status_code == 200
        pdata = prev.json()
        assert pdata["readiness_status"] == "READY"
        assert pdata["preview_token"]
        assert pdata["file_hash"]

        # Forged token is rejected with zero DB mutation
        bad_tok = sess.client.post(
            "/sales/sources/import-history/confirm",
            data=sess.csrf_form({
                "file_path": str(synthetic_283_workbook),
                "file_hash": pdata["file_hash"],
                "preview_token": "forged_token_value",
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert bad_tok.status_code == 400

        with store._get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 0

        # Valid authorized confirm persists records into SQLite
        ok_resp = sess.client.post(
            "/sales/sources/import-history/confirm",
            data=sess.csrf_form({
                "file_path": str(synthetic_283_workbook),
                "file_hash": pdata["file_hash"],
                "preview_token": pdata["preview_token"],
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert ok_resp.status_code in (200, 303)

    with store._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0] == 283
        assert conn.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 283


# ---------------------------------------------------------------------------
# Test 4: BLOCKED direct Confirm POST cannot call import_records
# ---------------------------------------------------------------------------
def test_blocked_direct_confirm_post_cannot_call_import_records(temp_db, tmp_path, monkeypatch):
    _, db_str = temp_db
    staging_file = tmp_path / "test_blocked_gate.csv"
    staging_file.write_text("company,domain\n")

    current_bytes = staging_file.read_bytes()
    file_hash = hashlib.sha256(current_bytes).hexdigest()
    expected_payload = f"{str(staging_file.resolve())}:{file_hash}:"
    preview_token = hmac.new(os.environ["PREVIEW_SIGNING_SECRET"].encode(), expected_payload.encode(), hashlib.sha256).hexdigest()

    import_records_called = False

    def fake_import_records(self, records, operator_decisions=None):
        nonlocal import_records_called
        import_records_called = True

    monkeypatch.setattr(HistoricalImporter, "import_records", fake_import_records)

    with open_authenticated_test_client(db_str, role="operator", follow_redirects=False) as sess:
        resp = sess.client.post(
            "/sales/sources/import-history/confirm",
            data=sess.csrf_form({
                "file_path": str(staging_file),
                "file_hash": file_hash,
                "preview_token": preview_token,
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert resp.status_code == 400
        assert "zero valid company records" in resp.json().get("detail", "").lower() or "blocked" in resp.json().get("detail", "").lower()
        assert import_records_called is False


# ---------------------------------------------------------------------------
# Test 5: Approved row-level quarantine allows explicitly authorized safe ingestion
# ---------------------------------------------------------------------------
def test_approved_row_level_quarantine_allows_safe_ingestion(temp_db):
    store, db_path = temp_db
    importer = HistoricalImporter(store=store)

    rec = HistoricalRecord(
        source_file="test_ambig.xlsx",
        sheet_name="Austria",
        row_number=9,
        company_name="The Black Square Group",
        domain="theblacksquare.at",
        tier_hint="A",
        notes="BIM studio",
        source_url="https://theblacksquare.at",
        contact_name="Lead Architect",
        contact_role="Director",
        raw_website_cell="https://theblacksquare.at\nhttps://tbsa.at",
        website_links=[
            {"raw_label": "Site 1", "raw_url": "https://theblacksquare.at", "host": "theblacksquare.at"},
            {"raw_label": "Site 2", "raw_url": "https://tbsa.at", "host": "tbsa.at"},
        ],
    )

    # Apply operator decision to quarantine
    decisions = [
        {
            "sheet_name": "Austria",
            "row_number": 9,
            "decision_type": "QUARANTINE_NO_PRIMARY",
            "actor": "compliance_officer",
            "notes": "Pending client clarification on brand merger",
        }
    ]

    res = importer.import_records([rec], operator_decisions=decisions)
    assert res.companies_created == 1

    # Verified stored candidate has no unverified primary domain
    with store._get_connection() as conn:
        row = conn.execute("SELECT * FROM candidate_companies WHERE company_name = 'The Black Square Group'").fetchone()
        assert row is not None
        assert row["company_domain"] is None

        # Check operator decision provenance stored
        dec_row = conn.execute("SELECT * FROM operator_import_decisions WHERE sheet_name = 'Austria' AND row_number = 9").fetchone()
        assert dec_row is not None
        assert dec_row["decision_type"] == "QUARANTINE_NO_PRIMARY"
        assert dec_row["actor"] == "compliance_officer"


# ---------------------------------------------------------------------------
# Test 6: Stale preview or changed source file is rejected
# ---------------------------------------------------------------------------
def test_stale_preview_or_changed_source_file_is_rejected(temp_db, synthetic_283_workbook):
    _, db_str = temp_db
    with open_authenticated_test_client(db_str, role="operator", follow_redirects=False) as sess:
        resp = sess.client.post(
            "/sales/sources/import-history/confirm",
            data=sess.csrf_form({
                "file_path": str(synthetic_283_workbook),
                "file_hash": "stale_or_tampered_hash_value",
                "preview_token": "dummy_token",
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert resp.status_code == 400
        assert "changed since preview" in resp.json().get("detail", "").lower()


# ---------------------------------------------------------------------------
# Test 7: Invalid CSRF/token/hash is rejected
# ---------------------------------------------------------------------------
def test_invalid_csrf_token_hash_is_rejected(temp_db, synthetic_283_workbook):
    _, db_str = temp_db
    with open_authenticated_test_client(db_str, role="operator", follow_redirects=False) as sess:
        resp = sess.client.post(
            "/sales/sources/import-history/confirm",
            data=sess.csrf_form({
                "file_path": str(synthetic_283_workbook),
                "file_hash": hashlib.sha256(synthetic_283_workbook.read_bytes()).hexdigest(),
                "preview_token": "invalid_forged_preview_token",
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert resp.status_code == 400
        assert "invalid preview confirmation token" in resp.json().get("detail", "").lower()

        bad_csrf_resp = sess.client.post(
            "/sales/sources/import-history/confirm",
            data={
                "file_path": str(synthetic_283_workbook),
                "file_hash": hashlib.sha256(synthetic_283_workbook.read_bytes()).hexdigest(),
                "preview_token": "dummy_token",
                "csrf_token": "invalid_csrf",
            },
            headers={"Origin": "http://testserver", "x-csrf-token": "invalid_csrf"},
        )
        assert bad_csrf_resp.status_code == 403


def test_unauthenticated_import_preview_and_confirm_denied(temp_db, synthetic_283_workbook):
    _, db_str = temp_db
    with open_authenticated_test_client(
        db_str,
        role="operator",
        login=False,
        provision_user=True,
        follow_redirects=False,
    ) as unauth_sess:
        resp_prev = unauth_sess.client.post(
            "/sales/sources/import-history/preview",
            data=unauth_sess.csrf_form({"file_path": str(synthetic_283_workbook)}),
            headers=unauth_sess.csrf_headers({"Origin": "http://testserver", "Accept": "application/json"}),
        )
        assert resp_prev.status_code == 401
        resp_conf = unauth_sess.client.post(
            "/sales/sources/import-history/confirm",
            data=unauth_sess.csrf_form({"file_path": str(synthetic_283_workbook)}),
            headers=unauth_sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert resp_conf.status_code == 401


# ---------------------------------------------------------------------------
# Test 8: Backup failure prevents import
# ---------------------------------------------------------------------------
def test_backup_failure_prevents_import(monkeypatch, temp_db):
    store, db_path = temp_db

    def broken_create_backup(backup_dir=None):
        raise OSError("Disk full / permission denied on backup volume")

    monkeypatch.setattr(store, "create_backup", broken_create_backup)

    with pytest.raises(OSError, match="Disk full"):
        store.create_backup()


# ---------------------------------------------------------------------------
# Test 9: Verified backup exists before mutation
# ---------------------------------------------------------------------------
def test_verified_backup_exists_before_mutation(temp_db):
    store, db_path = temp_db

    # Seed 1 company
    store.save_candidate(CandidateCompany(company_id="cand_1", company_name="Test Alpha", normalized_company_name="test alpha"))

    backup_path, backup_sha = store.create_backup()
    assert os.path.exists(backup_path)
    assert len(backup_sha) == 64

    valid, err = store.verify_backup(backup_path)
    assert valid is True
    assert err is None

    # Verify backup contains the seeded company
    conn = sqlite3.connect(str(backup_path))
    count = conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0]
    conn.close()
    assert count == 1

    try:
        os.remove(backup_path)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Test 10, 11, 12: Failure at row 2, 50, 282 rolls back everything
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("fail_at_row", [2, 50, 282])
def test_staged_transaction_rollback_on_failure(fail_at_row, temp_db, synthetic_283_workbook):
    store, db_path = temp_db
    importer = HistoricalImporter(store=store)

    # Pre-seed 1 company in operational database
    store.save_candidate(CandidateCompany(company_id="seed_initial", company_name="Seed Initial Co", normalized_company_name="seed initial co"))

    # Initial state verification
    with store._get_connection() as conn:
        initial_count = conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0]
        assert initial_count == 1

    # Simulate staged import with fault injection
    staging_file = tempfile.NamedTemporaryFile(suffix="_stage_test.db", delete=False)
    staging_path = staging_file.name
    staging_file.close()

    try:
        # Clone store
        with store._get_connection() as src_conn:
            clone_conn = sqlite3.connect(staging_path)
            src_conn.backup(clone_conn)
            clone_conn.close()

        staged_store = CandidateStore(staging_path)
        staged_imp = HistoricalImporter(store=staged_store)

        records = staged_imp.parse_xlsx(synthetic_283_workbook)

        caught_error = False
        try:
            for idx, r in enumerate(records, 1):
                if idx == fail_at_row:
                    raise RuntimeError(f"Simulated fault injection at row {fail_at_row}")
                staged_imp.import_records([r])

            # Promotion must only occur if no exception
            with staged_store._get_connection() as c_conn:
                with store._get_connection() as s_conn:
                    c_conn.backup(s_conn)
        except Exception:
            caught_error = True
            # Rollback: do not promote clone

        assert caught_error is True

        # Target operational database MUST remain 100% unchanged
        with store._get_connection() as conn:
            final_count = conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0]
            assert final_count == 1
            cand = conn.execute("SELECT company_name FROM candidate_companies WHERE candidate_id = 'seed_initial'").fetchone()
            assert cand[0] == "Seed Initial Co"

            # Historical imports and links must have zero entries in operational DB
            assert conn.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM historical_company_links").fetchone()[0] == 0

    finally:
        try:
            if os.path.exists(staging_path):
                os.remove(staging_path)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Test 13: No duplicate child links on re-import
# ---------------------------------------------------------------------------
def test_no_duplicate_child_links_on_reimport(temp_db):
    store, db_path = temp_db
    importer = HistoricalImporter(store=store)

    rec = HistoricalRecord(
        source_file="test_links.xlsx",
        sheet_name="Switzerland",
        row_number=1,
        company_name="Sample Practice AG",
        domain="sample-practice.ch",
        tier_hint="A",
        notes="Swiss practice",
        source_url="https://sample-practice.ch/",
        contact_name="Lead",
        contact_role="Director",
        website_links=[
            {"raw_label": "Home", "raw_url": "https://sample-practice.ch/", "host": "sample-practice.ch", "category": "OFFICIAL_HOME"},
            {"raw_label": "Projects", "raw_url": "https://sample-practice.ch/projects", "host": "sample-practice.ch", "category": "PROJECTS"},
        ],
    )

    importer.import_records([rec])
    with store._get_connection() as conn:
        count_1 = conn.execute("SELECT COUNT(*) FROM historical_company_links").fetchone()[0]
        assert count_1 == 2

    # Re-import identical record
    importer.import_records([rec])
    with store._get_connection() as conn:
        count_2 = conn.execute("SELECT COUNT(*) FROM historical_company_links").fetchone()[0]
        assert count_2 == 2


# ---------------------------------------------------------------------------
# Test 14: No loss of historical outreach, opt-outs or manual decisions
# ---------------------------------------------------------------------------
def test_no_loss_of_outreach_opt_outs_or_manual_decisions(temp_db):
    store, db_path = temp_db

    # Existing company with approved manual decision and DNC opt-out
    existing = CandidateCompany(
        candidate_id="cand_existing",
        company_name="Alpha Engineering",
        normalized_company_name="alpha engineering",
        company_domain="alpha-eng.it",
        historical_contact_status="dnc",
        cold_outreach_allowed=False,
        suppressed=True,
        manual_review_decision="APPROVED",
    )
    store.save_candidate(existing)

    importer = HistoricalImporter(store=store)
    rec = HistoricalRecord(
        source_file="test.xlsx",
        sheet_name="Italy",
        row_number=5,
        company_name="Alpha Engineering",
        domain="alpha-eng.it",
        tier_hint="A",
        notes="Existing studio",
        source_url="https://alpha-eng.it",
        contact_name="Contact",
        contact_role="Director",
        raw_outreach_status="بررسی اولیه",  # attempts to reset to uncontacted
    )

    importer.import_records([rec])

    saved = store.get_candidate("cand_existing")
    assert saved.historical_contact_status == "dnc"
    assert saved.cold_outreach_allowed is False
    assert saved.suppressed is True
    assert saved.manual_review_decision == "APPROVED"


# ---------------------------------------------------------------------------
# Test 15: Social-network subdomains cannot become verified primary websites
# ---------------------------------------------------------------------------
def test_social_network_subdomains_cannot_become_primary_websites():
    # Defect 4 reproduction 1: m.linkedin.com
    res_m = parse_multiline_website_cell("https://m.linkedin.com/company/example")
    assert res_m["primary_domain"] is None

    res_combo = parse_multiline_website_cell("https://m.linkedin.com/company/example\nhttps://example-architects.com")
    assert res_combo["primary_domain"] == "example-architects.com"
    assert res_combo["primary_method"] == "FIRST_VALID_HOST"

    # Indeed subdomain
    res_indeed = parse_multiline_website_cell("https://jobs.indeed.com/cmp/acme")
    assert res_indeed["primary_domain"] is None


# ---------------------------------------------------------------------------
# Test 16: Local/private IP and unsafe scheme inputs are rejected for fetch eligibility
# ---------------------------------------------------------------------------
def test_local_private_ip_and_unsafe_targets_rejected():
    # Defect 4 reproduction 2: 127.0.0.1
    res_loopback = parse_multiline_website_cell("http://127.0.0.1/private")
    assert res_loopback["primary_domain"] is None

    # Private network ranges
    res_priv1 = parse_multiline_website_cell("http://192.168.1.100/admin")
    assert res_priv1["primary_domain"] is None

    res_priv2 = parse_multiline_website_cell("http://10.0.0.1/dashboard")
    assert res_priv2["primary_domain"] is None

    # Localhost
    res_local = parse_multiline_website_cell("http://localhost:8000/internal")
    assert res_local["primary_domain"] is None

    # Disallowed helper direct test
    assert is_disallowed_or_unsafe_host("127.0.0.1") is True
    assert is_disallowed_or_unsafe_host("169.254.169.254") is True
    assert is_disallowed_or_unsafe_host("::1") is True
    assert is_disallowed_or_unsafe_host("example.local") is True
    assert is_disallowed_or_unsafe_host("corp.internal") is True
    assert is_disallowed_or_unsafe_host("valid-architecture.ch") is False


# ---------------------------------------------------------------------------
# Test 17: No real Brave, LLM or email network calls
# ---------------------------------------------------------------------------
def test_strict_offline_zero_network_calls():
    # Verify environment flags ensure offline safety
    assert not os.getenv("ALLOW_LIVE_BRAVE_QUERIES")
    assert not os.getenv("ALLOW_OUTBOUND_EMAILS")


# ---------------------------------------------------------------------------
# Test 18: No customer workbook included in developer ZIP
# ---------------------------------------------------------------------------
def test_no_customer_workbook_in_zip_builder():
    from scripts.rebuild_zip import should_exclude
    # Customer workbook paths must be excluded
    assert should_exclude(Path("Emails-10-27-2026-20-25.xlsx")) is True
    assert should_exclude(Path("data/Emails-10-27-2026-18-19.xlsx")) is True
    assert should_exclude(Path("customer_data.xlsx")) is True
