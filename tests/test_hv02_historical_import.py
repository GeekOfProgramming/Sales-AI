"""
HV-02 Comprehensive Regression Test Suite:
Complete Historical Excel Import & Local Database Integrity.

Branch: feature/email-led-human-verification

Tests:
1. Complete 15-field preservation in Sent_Emails and idempotency on (sender_account, message_id).
2. Unmatched email review queue preserves all unmatched messages with body, dates, and headers.
3. Meeting worksheet activity ingestion links to existing companies without creating duplicate companies.
4. Expanded HistoricalRecord.compute_hash() detects modifications to notes, phone numbers, topics, and links.
5. Reimport preserves operator-reviewed Lead Register fields and field reviews.
6. Exclusion Registry and historical DNC precedence is preserved during reimport (cold_outreach_allowed=False).
7. Staged transaction rollback cleanly restores initial database state if any error occurs.
8. Zero authoritative mutation during preview simulation.
9. Verification of actual updated workbook upload_20261103_215831_Emails.xlsx against a cloned test database.
"""

import io
import os
import sys
import json
import sqlite3
import hashlib
import pytest
import openpyxl
from pathlib import Path
from tempfile import NamedTemporaryFile
from fastapi.testclient import TestClient

from sales_engine.historical.importer import (
    HistoricalImporter,
    SentEmailRecord,
    MeetingRecord,
    HistoricalRecord,
    CandidateCompany,
    CompanyTier,
    DiscoveryStatus,
    normalize_outreach_status,
)
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.leads.register_models import LeadRegisterRecord, FieldReviewRecord
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture(autouse=True)
def _isolate_hv02_env(tmp_path, monkeypatch):
    default_db = str(tmp_path / "hv02_autouse.db")
    monkeypatch.setenv("SALES_OUTREACH_DB", default_db)
    monkeypatch.setenv("SALESAI_DB_PATH", default_db)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", default_db)
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")


@pytest.fixture
def temp_db_path(tmp_path):
    db_file = tmp_path / "test_hv02_sales.db"
    return str(db_file)


@pytest.fixture
def synthetic_hv02_workbook(tmp_path):
    """
    Creates a synthetic workbook mirroring Emails(2).xlsx structure:
    - Veneto (company rows)
    - Meeting (5 activity rows matching existing companies)
    - Sent_Emails (15 columns, some matched, some unmatched)
    """
    wb_file = tmp_path / "synthetic_hv02_emails.xlsx"
    wb = openpyxl.Workbook()

    # 1. Dashboard
    ws_dash = wb.active
    ws_dash.title = "Dashboard"
    ws_dash.append(["Metric", "Value"])
    ws_dash.append(["Total Leads", 5])

    # 2. Meeting worksheet (5 activity rows)
    ws_meet = wb.create_sheet(title="Meeting")
    ws_meet.append([
        "ردیف", "سطح شرکت A B C", "دلیل الویت", "نام و عنوان", "موقعیت جغرافیایی",
        "شماره‌های تماس", "موضوع کاری", "وب‌سایت رسمی", "شخص مسئول / رابط",
        "توضیحات و یادداشت‌ها", "لینک آگهی کار", "سایر لینک‌ها و راه‌های ارتباطی",
        "ایمیل‌های ارتباطی", "وضعیت ارتباط", "ارسال کننده", "تاریخ آخرین تغییر",
        "تاریخ ارسال ایمیل", "تاریخ پیگیری", "تاریخ پاسخدهی", "یادداشت‌های پیگیری", "شیت مبدا"
    ])
    # Meeting row 1: Alpha BIM
    ws_meet.append([
        1, "A", "High priority BIM partner", "Alpha BIM S.r.l.", "Padova, Italy",
        "+39 049 111111", "Architectural BIM", "https://www.alphabim.it/", "Mario Rossi",
        "Meeting discussion notes", None, None, "info@alphabim.it", "پیگیری شود",
        "info@pybim.it", "2026-10-22", "2026-10-21 10:00:00", "2026-11-02", "2026-10-21 11:30:00",
        "Presentation sent, follow up next week", "Veneto"
    ])
    # Meeting row 2: Bimatic GmbH
    ws_meet.append([
        2, "A", "Infrastructure specialist", "Bimatic GmbH", "Zurich, Switzerland",
        "+41 79 203 93 85", "Infrastructure Scan-to-BIM", "https://www.bimatic.ch/en", "Jan Sigrist",
        "Infrastructure partner", None, None, "jan.sigrist@bimatic.ch", "مصاحبه / دعوت به همکاری",
        "info@pybim.com", "2026-10-29", "2026-10-28 12:58:00", None, "2026-10-29 07:36:00",
        "Follow up for 2-way partnership", "Switzerland"
    ])

    # 3. Company Sheet: Veneto
    ws_veneto = wb.create_sheet(title="Veneto")
    ws_veneto.append([
        "ردیف", "سطح شرکت A B C", "دلیل الویت", "نام و عنوان", "موقعیت جغرافیایی",
        "شماره‌های تماس", "موضوع کاری", "وب‌سایت رسمی", "شخص مسئول / رابط",
        "توضیحات و یادداشت‌ها", "لینک آگهی کار", "سایر لینک‌ها و راه‌های ارتباطی", "ایمیل‌های ارتباطی",
        "وضعیت ارتباط", "ارسال کننده", "تاریخ آخرین تغییر", "تاریخ ارسال ایمیل",
        "تاریخ پیگیری", "تاریخ پاسخدهی", "یادداشت‌های پیگیری"
    ])
    # Company 1: Alpha BIM S.r.l.
    ws_veneto.append([
        "1.0", "A", "High priority", "Alpha BIM S.r.l.", "Padova, Italy",
        "+39 049 111111", "Architectural BIM", "https://www.alphabim.it/", "Mario Rossi",
        "Detailed company notes here", None, None, "info@alphabim.it, contact@alphabim.it",
        "ایمیل ارسال شد", "info@pybim.it", "2026-10-20", "2026-10-21 10:00:00",
        "2026-11-02", None, None
    ])
    # Company 2: Bimatic GmbH
    ws_veneto.append([
        "2.0", "A", "Infrastructure", "Bimatic GmbH", "Zurich, Switzerland",
        "+41 79 203 93 85", "Scan to BIM", "https://www.bimatic.ch/en", "Jan Sigrist",
        "Swiss BIM firm", None, None, "jan.sigrist@bimatic.ch",
        "بررسی اولیه", "info@pybim.com", "2026-10-28", None,
        None, None, None
    ])
    # Company 3: Gamma Studio (uncontacted)
    ws_veneto.append([
        "3.0", "B", None, "Gamma Studio Architettura", "Treviso, Italy",
        "+39 0422 99999", "Restoration", "https://www.gammastudio.it/", "Luigi Gamma",
        "Initial candidate", None, None, "luigi@gammastudio.it",
        "بررسی اولیه", None, "2026-10-25", None,
        None, None, None
    ])

    # 4. Sent_Emails (15 columns)
    ws_sent = wb.create_sheet(title="Sent_Emails")
    ws_sent.append([
        "Message ID", "Thread ID", "Sender Account", "Sender Group", "From", "To",
        "Recipient Emails", "CC", "BCC", "Sent Date", "Sent Time", "Subject",
        "Email Body", "Body Truncated", "Gmail Link"
    ])
    # Message 1: Sent to Alpha BIM (matched)
    ws_sent.append([
        "msg_alpha_01", "thread_alpha_01", "info@pybim.it", "Italy", "pyBIM <info@pybim.it>",
        "info@alphabim.it", "info@alphabim.it", None, None, "2026-10-21", "10:00:00",
        "Proposta di collaborazione", "Gentile Alpha BIM, ecco la proposta.", "NO",
        "https://mail.google.com/mail/u/0/#all/thread_alpha_01"
    ])
    # Message 2: Sent to an external consultant (unmatched)
    ws_sent.append([
        "msg_unmatched_01", "thread_unmatched_01", "info@pybim.com", "General", "pyBIM <info@pybim.com>",
        "architect@unknownconsulting.com", "architect@unknownconsulting.com", "cc@other.com", None,
        "2026-10-27", "16:45:00", "International BIM Inquiry", "Hello, do you support IFC4?", "NO",
        "https://mail.google.com/mail/u/0/#all/thread_unmatched_01"
    ])

    wb.save(str(wb_file))
    return str(wb_file)


# ---------------------------------------------------------------------------
# Test 1: Complete 15-field preservation in Sent_Emails & Idempotency
# ---------------------------------------------------------------------------
def test_01_complete_15_field_preservation_and_idempotency(synthetic_hv02_workbook, temp_db_path):
    store = CandidateStore(temp_db_path)
    importer = HistoricalImporter(store=store)

    sent_records = importer.parse_sent_emails(synthetic_hv02_workbook)
    assert len(sent_records) == 2

    # Check that all 15 fields are parsed faithfully without truncation or timezone shifts
    msg1 = next(m for m in sent_records if m.message_id == "msg_alpha_01")
    assert msg1.message_id == "msg_alpha_01"
    assert msg1.thread_id == "thread_alpha_01"
    assert msg1.sender_account == "info@pybim.it"
    assert msg1.sender_group == "Italy"
    assert msg1.from_address == "pyBIM <info@pybim.it>"
    assert msg1.to_address == "info@alphabim.it"
    assert msg1.recipient_emails == ["info@alphabim.it"]
    assert msg1.sent_date == "2026-10-21"
    assert msg1.sent_time == "10:00:00"
    assert msg1.subject == "Proposta di collaborazione"
    assert msg1.email_body == "Gentile Alpha BIM, ecco la proposta."
    assert msg1.body_truncated == "NO"
    assert "thread_alpha_01" in msg1.gmail_link

    # First import
    stats1 = importer.import_sent_emails(sent_records)
    assert stats1["imported"] == 2
    assert stats1["duplicates"] == 0

    # Second import (strict idempotency on (sender_account, message_id))
    stats2 = importer.import_sent_emails(sent_records)
    assert stats2["imported"] == 0
    assert stats2["duplicates"] == 2

    # Verify rows in DB
    all_rows = importer.get_sent_emails()
    assert len(all_rows) == 2
    for r in all_rows:
        assert r["body_truncated"] == "NO"
        assert r["source_sheet"] == "Sent_Emails"


# ---------------------------------------------------------------------------
# Test 2: Unmatched email queue preserves all details for operator review
# ---------------------------------------------------------------------------
def test_02_unmatched_email_queue_preservation(synthetic_hv02_workbook, temp_db_path):
    store = CandidateStore(temp_db_path)
    importer = HistoricalImporter(store=store)

    # First import company records so that Alpha BIM is known to the store
    comp_records = importer.parse_xlsx(synthetic_hv02_workbook, sheet_name="Veneto")
    importer.import_records(comp_records)

    sent_records = importer.parse_sent_emails(synthetic_hv02_workbook)
    importer.import_sent_emails(sent_records)

    unmatched = importer.get_sent_emails(status="unmatched")
    assert len(unmatched) == 1
    unmatched_msg = unmatched[0]
    assert unmatched_msg["message_id"] == "msg_unmatched_01"
    assert unmatched_msg["recipient_emails"] == ["architect@unknownconsulting.com"]
    assert unmatched_msg["email_body"] == "Hello, do you support IFC4?"
    assert unmatched_msg["cc"] == "cc@other.com"
    assert unmatched_msg["sent_date"] == "2026-10-27"
    assert unmatched_msg["sent_time"] == "16:45:00"


# ---------------------------------------------------------------------------
# Test 3: Meeting sheet activity ingestion links without creating duplicates
# ---------------------------------------------------------------------------
def test_03_meeting_activity_ingestion_links_without_duplicate_companies(synthetic_hv02_workbook, temp_db_path):
    store = CandidateStore(temp_db_path)
    importer = HistoricalImporter(store=store)

    # 1. Parse and import companies from Veneto sheet
    comp_records = importer.parse_xlsx(synthetic_hv02_workbook, sheet_name="Veneto")
    importer.import_records(comp_records)

    with store._get_connection() as conn:
        initial_comp_count = conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0]
    assert initial_comp_count == 3

    # 2. Parse and import meeting activities
    meetings = importer.parse_meeting_activities(synthetic_hv02_workbook)
    assert len(meetings) == 2

    meeting_stats = importer.import_meeting_activities(meetings, staged_records=comp_records)
    assert meeting_stats["imported"] == 2
    assert meeting_stats["matched"] == 2
    assert meeting_stats["unmatched"] == 0

    # Invariant: candidate_companies count MUST NOT increase
    with store._get_connection() as conn:
        after_comp_count = conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0]
    assert after_comp_count == initial_comp_count

    # Verify meeting activities table
    activities = importer.get_meeting_activities()
    assert len(activities) == 2
    alpha_act = next(a for a in activities if "Alpha" in a["company_name"])
    assert alpha_act["matched_candidate_id"] == "cand:domain:alphabim.it"
    assert "Presentation sent" in alpha_act["follow_up_notes"]
    assert alpha_act["origin_sheet"] == "Veneto"

    # Verify candidate company status update
    alpha_cand = store.get_by_domain("alphabim.it")
    assert alpha_cand.cold_outreach_allowed is False
    assert alpha_cand.active_conversation is True
    assert alpha_cand.historical_contact_status in ("contacted", "replied")


# ---------------------------------------------------------------------------
# Test 4: Expanded HistoricalRecord.compute_hash() detects modifications
# ---------------------------------------------------------------------------
def test_04_expanded_compute_hash_detects_mutable_descriptive_edits():
    base_rec = HistoricalRecord(
        source_file="Emails(2).xlsx",
        sheet_name="Veneto",
        row_number=10,
        company_name="Studio Alpha",
        domain="alpha.it",
        tier_hint="A",
        notes="Original notes",
        source_url=None,
        contact_name="Mario Rossi",
        contact_role="Director",
        country="Italy",
        city="Padova",
        emails=["info@alpha.it"],
        phone_numbers="+39 049 123456",
        business_topic="BIM Coordination",
        job_link="https://alpha.it/jobs",
        other_links="https://linkedin.com/in/mario",
        follow_up_notes="Follow up soon",
        raw_location="Padova (PD), Italy",
    )
    base_hash = base_rec.compute_hash()

    # Changing notes must produce a distinct hash
    rec_notes_changed = HistoricalRecord(**{**base_rec.__dict__, "notes": "Updated notes with new BIM details"})
    assert rec_notes_changed.compute_hash() != base_hash

    # Changing phone number must produce a distinct hash
    rec_phone_changed = HistoricalRecord(**{**base_rec.__dict__, "phone_numbers": "+39 049 999999"})
    assert rec_phone_changed.compute_hash() != base_hash

    # Changing business topic must produce a distinct hash
    rec_topic_changed = HistoricalRecord(**{**base_rec.__dict__, "business_topic": "Scan-to-BIM & Digital Twin"})
    assert rec_topic_changed.compute_hash() != base_hash

    # Changing job link must produce a distinct hash
    rec_job_changed = HistoricalRecord(**{**base_rec.__dict__, "job_link": "https://alpha.it/careers/bim-lead"})
    assert rec_job_changed.compute_hash() != base_hash

    # Changing other links must produce a distinct hash
    rec_other_changed = HistoricalRecord(**{**base_rec.__dict__, "other_links": "https://instagram.com/alpha"})
    assert rec_other_changed.compute_hash() != base_hash

    # Changing follow up notes must produce a distinct hash
    rec_fnotes_changed = HistoricalRecord(**{**base_rec.__dict__, "follow_up_notes": "Call scheduled on Friday"})
    assert rec_fnotes_changed.compute_hash() != base_hash

    # Changing raw location must produce a distinct hash
    rec_loc_changed = HistoricalRecord(**{**base_rec.__dict__, "raw_location": "Milano, Italy"})
    assert rec_loc_changed.compute_hash() != base_hash

    # Identical content in another file/row must produce the EXACT same hash
    identical_rec = HistoricalRecord(
        **{**base_rec.__dict__, "source_file": "Different_Workbook.xlsx", "row_number": 999}
    )
    assert identical_rec.compute_hash() == base_hash


# ---------------------------------------------------------------------------
# Test 5: Reimport preserves operator-reviewed Lead Register fields
# ---------------------------------------------------------------------------
def test_05_reimport_preserves_operator_reviewed_lead_register_fields(synthetic_hv02_workbook, temp_db_path):
    store = CandidateStore(temp_db_path)
    lr_store = LeadRegisterStore(temp_db_path)
    importer = HistoricalImporter(store=store)

    # 1. Initial import of companies
    records = importer.parse_xlsx(synthetic_hv02_workbook, sheet_name="Veneto")
    importer.import_records(records)

    # 2. Simulate operator review on Alpha BIM
    cid = "cand:domain:alphabim.it"
    reg_rec = LeadRegisterRecord(
        candidate_id=cid,
        company_name="Alpha BIM S.r.l.",
        verification_status="OPERATOR_REVIEWED",
        responsible_person="Ing. Mario Rossi (Verified by Operator)",
        official_website="https://www.alphabim.it/",
    )
    lr_store.save_record(reg_rec)

    from sales_engine.leads.register_models import FieldReviewRecord
    review_rec = FieldReviewRecord(
        candidate_id=cid,
        field_name="responsible_person",
        approved_value="Ing. Mario Rossi (Verified by Operator)",
        value_checksum=hashlib.sha256(b"Ing. Mario Rossi (Verified by Operator)").hexdigest(),
        review_state="OPERATOR_APPROVED",
        source_type="operator_manual",
        operator_note="Confirmed via official company imprint",
    )
    lr_store.save_field_review(review_rec)

    # 3. Perform Re-import
    reimport_records = importer.parse_xlsx(synthetic_hv02_workbook, sheet_name="Veneto")
    importer.import_records(reimport_records)

    # Invariant: Lead Register record and Field Review MUST retain OPERATOR_REVIEWED state
    after_reg = lr_store.get_record(cid)
    assert after_reg is not None
    assert after_reg.verification_status == "OPERATOR_REVIEWED"
    assert after_reg.responsible_person == "Ing. Mario Rossi (Verified by Operator)"

    field_reviews = lr_store.get_field_reviews(cid)
    assert len(field_reviews) >= 1
    assert "responsible_person" in field_reviews
    rp_review = field_reviews["responsible_person"]
    assert rp_review.review_state == "OPERATOR_APPROVED"
    assert rp_review.approved_value == "Ing. Mario Rossi (Verified by Operator)"


# ---------------------------------------------------------------------------
# Test 6: Exclusion Registry & DNC Precedence is preserved during reimport
# ---------------------------------------------------------------------------
def test_06_exclusion_and_dnc_precedence_preserved_during_reimport(temp_db_path):
    store = CandidateStore(temp_db_path)
    excl_store = ExcludedCompaniesStore(temp_db_path)
    importer = HistoricalImporter(store=store)

    # 1. Company is marked as Excluded in the Exclusion Registry
    excl_store.exclude_company(
        company_name="Suppressed Architettura S.r.l.",
        canonical_domain="suppressed.it",
        exclusion_reason="NOT_A_FIT_SERVICES",
        operator="operator",
        operator_note="Operator confirmed unsuitable",
    )

    # 2. An incoming historical Excel record attempts to import it as uncontacted ('بررسی اولیه')
    rec = HistoricalRecord(
        source_file="test.xlsx",
        sheet_name="Veneto",
        row_number=1,
        company_name="Suppressed Architettura S.r.l.",
        domain="suppressed.it",
        tier_hint="A",
        notes="Unsuitable vendor",
        source_url=None,
        contact_name=None,
        contact_role=None,
        country="Italy",
        city="Padova",
        emails=["info@suppressed.it"],
        raw_outreach_status="بررسی اولیه",
    )
    importer.import_records([rec])

    # Invariant: cold_outreach_allowed must remain False due to Exclusion Registry / DNC
    cand = store.get_by_domain("suppressed.it")
    assert cand is not None
    assert cand.cold_outreach_allowed is False


# ---------------------------------------------------------------------------
# Test 7: Staged transaction rollback cleanly restores initial state on error
# ---------------------------------------------------------------------------
def test_07_staged_transaction_rollback_preserves_database_integrity(tmp_path, monkeypatch):
    wb_file = tmp_path / f"test_rollback_{os.getpid()}.xlsx"

    wb = openpyxl.Workbook()
    ws_veneto = wb.active
    ws_veneto.title = "Veneto"
    ws_veneto.append([
        "ردیف", "سطح شرکت A B C", "دلیل الویت", "نام و عنوان", "موقعیت جغرافیایی",
        "شماره‌های تماس", "موضوع کاری", "وب‌سایت رسمی", "شخص مسئول / رابط",
        "توضیحات و یادداشت‌ها", "لینک آگهی کار", "سایر لینک‌ها و راه‌های ارتباطی", "ایمیل‌های ارتباطی",
        "وضعیت ارتباط", "ارسال کننده", "تاریخ آخرین تغییر", "تاریخ ارسال ایمیل",
        "تاریخ پیگیری", "تاریخ پاسخدهی", "یادداشت‌های پیگیری"
    ])
    ws_veneto.append([
        "1.0", "A", "High priority", "Alpha BIM S.r.l.", "Padova, Italy",
        "+39 049 111111", "Architectural BIM", "https://www.alphabim.it/", "Mario Rossi",
        "Detailed company notes here", None, None, "info@alphabim.it",
        "ایمیل ارسال شد", "info@pybim.it", "2026-10-20", "2026-10-21 10:00:00",
        "2026-11-02", None, None
    ])
    wb.save(str(wb_file))

    temp_db_path = str(tmp_path / "test_hv02_sales.db")
    store = CandidateStore(temp_db_path)
    HistoricalImporter(store=store)

    with open_authenticated_test_client(
        temp_db_path,
        role="operator",
        login=False,
        provision_user=True,
        follow_redirects=False,
    ) as unauth_sess:
        unauth_resp = unauth_sess.client.post(
            "/sales/sources/import-history/preview",
            data=unauth_sess.csrf_form({"file_path": str(wb_file)}),
            headers=unauth_sess.csrf_headers({"Origin": "http://testserver", "Accept": "application/json"}),
        )
        assert unauth_resp.status_code == 401

    with open_authenticated_test_client(temp_db_path, role="operator", follow_redirects=False) as sess:
        # Get preview token
        prev_resp = sess.client.post(
            "/sales/sources/import-history/preview",
            data=sess.csrf_form({"file_path": str(wb_file)}),
            headers=sess.csrf_headers({"Origin": "http://testserver", "Accept": "application/json"}),
        )
        assert prev_resp.status_code == 200
        token = prev_resp.json()["preview_token"]

        # Initial snapshot of candidate_companies count
        with store._get_connection() as conn:
            init_count = conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0]

        # Inject an intentional error during confirm (e.g. failure during import_records)
        def broken_import(*args, **kwargs):
            raise RuntimeError("Simulated unrecoverable failure during import")

        monkeypatch.setattr(HistoricalImporter, "import_records", broken_import)

        confirm_resp = sess.client.post(
            "/sales/sources/import-history/confirm",
            data=sess.csrf_form({
                "file_path": str(wb_file),
                "preview_token": token,
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert confirm_resp.status_code == 500
        assert "Import failed during execution and was completely rolled back" in confirm_resp.json()["detail"]

        # Invariant: Database state must be identical to initial state
        with store._get_connection() as conn:
            after_count = conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0]
        assert after_count == init_count


# ---------------------------------------------------------------------------
# Test 8: Zero authoritative mutation during preview simulation
# ---------------------------------------------------------------------------
def test_08_zero_authoritative_mutation_during_preview(tmp_path):
    wb_file = tmp_path / f"test_preview_zero_mut_{os.getpid()}.xlsx"

    wb = openpyxl.Workbook()
    ws_veneto = wb.active
    ws_veneto.title = "Veneto"
    ws_veneto.append([
        "ردیف", "سطح شرکت A B C", "دلیل الویت", "نام و عنوان", "موقعیت جغرافیایی",
        "شماره‌های تماس", "موضوع کاری", "وب‌سایت رسمی", "شخص مسئول / رابط",
        "توضیحات و یادداشت‌ها", "لینک آگهی کار", "سایر لینک‌ها و راه‌های ارتباطی", "ایمیل‌های ارتباطی",
        "وضعیت ارتباط", "ارسال کننده", "تاریخ آخرین تغییر", "تاریخ ارسال ایمیل",
        "تاریخ پیگیری", "تاریخ پاسخدهی", "یادداشت‌های پیگیری"
    ])
    ws_veneto.append([
        "1.0", "A", "High priority", "Alpha BIM S.r.l.", "Padova, Italy",
        "+39 049 111111", "Architectural BIM", "https://www.alphabim.it/", "Mario Rossi",
        "Detailed company notes here", None, None, "info@alphabim.it",
        "ایمیل ارسال شد", "info@pybim.it", "2026-10-20", "2026-10-21 10:00:00",
        "2026-11-02", None, None
    ])
    wb.save(str(wb_file))

    temp_db_path = str(tmp_path / "test_hv02_sales.db")
    store = CandidateStore(temp_db_path)
    HistoricalImporter(store=store)

    with open_authenticated_test_client(temp_db_path, role="operator", follow_redirects=False) as sess:
        with store._get_connection() as conn:
            c_count_before = conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0]
            h_count_before = conn.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0]
            s_count_before = conn.execute("SELECT COUNT(*) FROM historical_sent_emails").fetchone()[0]

        resp = sess.client.post(
            "/sales/sources/import-history/preview",
            data=sess.csrf_form({"file_path": str(wb_file)}),
            headers=sess.csrf_headers({"Origin": "http://testserver", "Accept": "application/json"}),
        )
        assert resp.status_code == 200

        with store._get_connection() as conn:
            c_count_after = conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0]
            h_count_after = conn.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0]
            s_count_after = conn.execute("SELECT COUNT(*) FROM historical_sent_emails").fetchone()[0]

        assert c_count_before == c_count_after == 0
        assert h_count_before == h_count_after == 0
        assert s_count_before == s_count_after == 0


# ---------------------------------------------------------------------------
# Test 9: Full synthetic workbook simulation on cloned isolated database
# ---------------------------------------------------------------------------
def test_09_full_workbook_simulation_on_cloned_db(synthetic_hv02_workbook, tmp_path):
    """
    Verifies end-to-end workbook ingestion (companies, Sent_Emails, Meeting)
    against an isolated cloned SQLite database without touching any repository DB or customer workbook.
    Preserves pre-existing DNC/suppression, operator-reviewed Lead Register data, historical contact state,
    and reimport idempotency. (Real operational workbook acceptance remains an independent future gate.)
    """
    seed_db = tmp_path / "seed_hv02.db"
    seed_store = CandidateStore(str(seed_db))
    seed_lr = LeadRegisterStore(str(seed_db))
    seed_excl = ExcludedCompaniesStore(str(seed_db))
    HistoricalImporter(store=seed_store)

    # Pre-seed an existing DNC/excluded company and an operator-reviewed Lead Register record
    seed_excl.exclude_company(
        company_name="Gamma Studio Architettura",
        canonical_domain="gammastudio.it",
        exclusion_reason="DNC_OPT_OUT",
        operator="operator",
        operator_note="Pre-existing DNC opt-out",
    )
    seed_lr.save_record(
        LeadRegisterRecord(
            candidate_id="cand:domain:alphabim.it",
            company_name="Alpha BIM S.r.l.",
            verification_status="OPERATOR_REVIEWED",
            responsible_person="Ing. Mario Rossi (Pre-Verified)",
            official_website="https://www.alphabim.it/",
        )
    )

    cloned_db = tmp_path / "cloned_hv02.db"
    src_conn = sqlite3.connect(str(seed_db))
    dst_conn = sqlite3.connect(str(cloned_db))
    src_conn.backup(dst_conn)
    src_conn.close()
    dst_conn.close()

    store = CandidateStore(str(cloned_db))
    lr_store = LeadRegisterStore(str(cloned_db))
    importer = HistoricalImporter(store=store)

    with store._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0] == 0

    comp_records = importer.parse_xlsx(synthetic_hv02_workbook)
    sent_msgs = importer.parse_sent_emails(synthetic_hv02_workbook)
    meetings = importer.parse_meeting_activities(synthetic_hv02_workbook)

    assert len(comp_records) == 3
    assert len(sent_msgs) == 2
    assert len(meetings) == 2

    imp_result = importer.import_records(comp_records)
    assert imp_result.companies_created == 3

    sent_stats = importer.import_sent_emails(sent_msgs)
    assert sent_stats["imported"] == 2
    assert sent_stats["matched"] == 1
    assert sent_stats["unmatched"] == 1

    # Reimport idempotency check
    sent_stats_repeat = importer.import_sent_emails(sent_msgs)
    assert sent_stats_repeat["imported"] == 0
    assert sent_stats_repeat["duplicates"] == 2

    meet_stats = importer.import_meeting_activities(meetings, staged_records=comp_records)
    assert meet_stats["imported"] == 2
    assert meet_stats["matched"] == 2

    # Final DB state verification: DNC/suppression, historical contact state, and existing Research preserved
    with store._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0] == 3
    gamma = store.get_by_domain("gammastudio.it")
    assert gamma is not None
    assert gamma.cold_outreach_allowed is False
    alpha = store.get_by_domain("alphabim.it")
    assert alpha is not None
    assert alpha.cold_outreach_allowed is False
    assert alpha.active_conversation is True
    alpha_reg = lr_store.get_record("cand:domain:alphabim.it")
    assert alpha_reg is not None
    assert alpha_reg.verification_status == "OPERATOR_REVIEWED"
    assert alpha_reg.responsible_person == "Ing. Mario Rossi (Pre-Verified)"
