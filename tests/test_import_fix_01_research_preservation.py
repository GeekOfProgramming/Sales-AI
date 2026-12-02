import json
import sqlite3
from pathlib import Path
import pytest

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany, CompanyTier, DiscoveryStatus
from sales_engine.historical.importer import HistoricalImporter, HistoricalRecord
from sales_engine.leads.register_models import FieldReviewRecord, LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore


@pytest.fixture
def env(tmp_path):
    db_path = tmp_path / "import_fix_01.db"
    store = CandidateStore(db_path=str(db_path))
    reg_store = LeadRegisterStore(db_path=str(db_path))
    reg_store._init_db()
    importer = HistoricalImporter(store=store)
    return {"db_path": db_path, "store": store, "reg_store": reg_store, "importer": importer}


def _make_record(
    *,
    row_number: int,
    company_name: str,
    domain: str,
    tier_hint: str = "B",
    priority_reason: str = None,
    notes: str = None,
    emails=None,
    phone_numbers: str = None,
    business_topic: str = None,
    raw_location: str = None,
    job_link: str = None,
    other_links: str = None,
    contact_name: str = None,
    raw_outreach_status: str = "بررسی اولیه",
    source_file: str = "synthetic_batch.xlsx",
    sheet_name: str = "Batch01",
) -> HistoricalRecord:
    return HistoricalRecord(
        source_file=source_file,
        sheet_name=sheet_name,
        row_number=row_number,
        company_name=company_name,
        domain=domain,
        tier_hint=tier_hint,
        priority_reason=priority_reason,
        notes=notes,
        emails=list(emails or []),
        phone_numbers=phone_numbers,
        business_topic=business_topic,
        raw_location=raw_location,
        city="Bolzano",
        country="Italy",
        job_link=job_link,
        other_links=other_links,
        contact_name=contact_name,
        raw_outreach_status=raw_outreach_status,
        source_url=f"https://{domain}",
        raw_row={
            "row_number": row_number,
            "company_name": company_name,
            "domain": domain,
            "tier_hint": tier_hint,
            "priority_reason": priority_reason,
            "notes": notes,
            "emails": emails or [],
        },
    )


def test_01_duplicate_domains_preserve_both_rows_and_complementary_research(env):
    importer: HistoricalImporter = env["importer"]
    store: CandidateStore = env["store"]
    reg_store: LeadRegisterStore = env["reg_store"]
    db_path: Path = env["db_path"]

    r1 = _make_record(
        row_number=2,
        company_name="Exact Studio S.r.l.",
        domain="exact.bz.it",
        tier_hint="C",
        priority_reason="Initial Revit drafting fit",
        notes="Row 2 note: structural Revit/Allplan experience.",
        emails=["info@exact.bz.it"],
        phone_numbers="+39 0472 111111",
        other_links="https://exact.bz.it/team",
        raw_outreach_status="ایمیل ارسال شد",
    )
    r2 = _make_record(
        row_number=28,
        company_name="Exact Studio S.r.l.",
        domain="exact.bz.it",
        tier_hint="A",
        priority_reason="Caldaro Verifica executive record",
        notes="Row 28 note: Verifica project in Caldaro.",
        emails=["info@exact.bz.it", "tecnico@exact.bz.it"],
        business_topic="Structural Verifica & BIM",
        job_link="https://exact.bz.it/careers",
        other_links="https://exact.bz.it/team\nhttps://exact.bz.it/projects",
        raw_outreach_status="ایمیل ارسال شد",
    )

    res = importer.import_lead_research_records([r1, r2])
    assert res.companies_created == 1
    assert res.duplicates_consolidated == 1

    cand = store.get_by_domain("exact.bz.it")
    assert cand is not None
    # First row's tier is not silently overwritten by last-row-wins
    assert cand.company_tier == CompanyTier.tier_3
    assert any("incoming_tier=A" in e for e in cand.tier_evidence)
    assert any(
        isinstance(si, str)
        and "research_conflict" in si
        and "priority_level" in json.loads(si).get("conflicts", {})
        for si in cand.source_identities
    )

    reg = reg_store.get_explicit_record(cand.candidate_id)
    assert reg is not None
    assert reg.priority_level == "C"
    assert reg.priority_rationale == "Initial Revit drafting fit"
    # Missing fields from row 2 filled by row 28
    assert reg.business_activities == "Structural Verifica & BIM"
    assert reg.job_advertisement_links == "https://exact.bz.it/careers"
    # Both notes preserved and conflict surfaced
    assert "Row 2 note: structural Revit/Allplan experience." in reg.descriptions_and_notes
    assert "Row 28 note: Verifica project in Caldaro." in reg.descriptions_and_notes
    assert "[Conflict | synthetic_batch.xlsx Batch01 R28]" in reg.descriptions_and_notes
    # Contacts & evidence URLs deduplicated
    assert reg.contact_email_addresses == "info@exact.bz.it,tecnico@exact.bz.it"
    assert reg.evidence_urls == [
        "https://exact.bz.it",
        "https://exact.bz.it/team",
        "https://exact.bz.it/careers",
        "https://exact.bz.it/projects",
    ]

    # Both raw source rows preserved in historical_imports
    with sqlite3.connect(str(db_path)) as conn:
        hi_rows = conn.execute(
            "SELECT row_number, raw_row_json FROM historical_imports WHERE canonical_domain = 'exact.bz.it' ORDER BY row_number"
        ).fetchall()
    assert [r[0] for r in hi_rows] == [2, 28]
    assert json.loads(hi_rows[0][1])["notes"] == "Row 2 note: structural Revit/Allplan experience."
    assert json.loads(hi_rows[1][1])["notes"] == "Row 28 note: Verifica project in Caldaro."


def test_02_existing_candidate_preserves_identity_tier_priority_provenance_and_fills_missing(env):
    importer: HistoricalImporter = env["importer"]
    store: CandidateStore = env["store"]
    reg_store: LeadRegisterStore = env["reg_store"]

    cid = "cand:domain:biesseingegneria.it"
    store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="BIESSE Ingegneria S.r.l.",
            normalized_company_name="biesse ingegneria srl",
            company_domain="biesseingegneria.it",
            country="Italy",
            city="Milan",
            company_tier=CompanyTier.tier_1,
            historical_contact_status="contacted",
            cold_outreach_allowed=False,
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            record_number=1060,
            priority_level="A",
            priority_rationale=None,  # Missing -> should be filled safely
            company_name="BIESSE Ingegneria S.r.l.",
            geographic_location="Via Alberto da Giussano 7, 20145 Milano",
            business_activities="Structural Engineering",
            descriptions_and_notes="Existing curated description.",
            contact_email_addresses="info@biesseingegneria.it",
            provenance_source="historical_excel_import",
            verification_status="Verified",
        )
    )

    incoming = _make_record(
        row_number=41,
        company_name="BIESSE Ingegneria S.r.l. - Updated Name",
        domain="biesseingegneria.it",
        tier_hint="B",
        priority_reason="Complementary structural collaudo fit",
        notes="New incoming workbook note.",
        emails=["info@biesseingegneria.it", "studio@biesseingegneria.it"],
        contact_name="Ing. Rossi",  # Missing -> should be filled
        business_topic="Collaudo statico",
        raw_outreach_status="بررسی اولیه",  # Must NOT downgrade contacted -> uncontacted!
        source_file="bolzano_batch.xlsx",
    )

    importer.import_lead_research_records([incoming])

    cand = store.get_candidate(cid)
    assert cand.company_tier == CompanyTier.tier_1
    assert cand.historical_contact_status == "contacted"
    assert cand.cold_outreach_allowed is False
    assert any("incoming_tier=B" in e for e in cand.tier_evidence)
    assert any(
        isinstance(si, str)
        and "research_conflict" in si
        and json.loads(si).get("source_file") == "bolzano_batch.xlsx"
        and json.loads(si).get("row_number") == 41
        and json.loads(si)["conflicts"]["priority_level"]["incoming"] == "B"
        and json.loads(si)["conflicts"]["descriptions_and_notes"]["incoming"] == "New incoming workbook note."
        for si in cand.source_identities
    )

    reg = reg_store.get_explicit_record(cid)
    assert reg.record_number == 1060
    assert reg.priority_level == "A"
    assert reg.provenance_source == "historical_excel_import"
    assert reg.verification_status == "Verified"
    assert reg.company_name == "BIESSE Ingegneria S.r.l."
    assert reg.business_activities == "Structural Engineering"
    assert reg.descriptions_and_notes == "Existing curated description."
    # Missing fields safely filled & contacts merged
    assert reg.priority_rationale == "Complementary structural collaudo fit"
    assert reg.responsible_person == "Ing. Rossi"
    assert reg.contact_email_addresses == "info@biesseingegneria.it,studio@biesseingegneria.it"


def test_03_operator_approved_field_reviews_and_reviewed_records_never_overwritten(env):
    importer: HistoricalImporter = env["importer"]
    store: CandidateStore = env["store"]
    reg_store: LeadRegisterStore = env["reg_store"]

    cid = "cand:domain:approvedfirm.it"
    store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Approved Firm S.r.l.",
            normalized_company_name="approved firm srl",
            company_domain="approvedfirm.it",
            country="Italy",
            city="Bolzano",
            company_tier=CompanyTier.tier_1,
            cold_outreach_allowed=False,
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            record_number=501,
            priority_level="A",
            company_name="Approved Firm S.r.l.",
            responsible_person="",  # Empty in record, but operator-approved as empty/verified
            descriptions_and_notes="Operator approved note.",
            provenance_source="operator_researched",
            verification_status="Unverified",
        )
    )
    reg_store.save_field_review(
        FieldReviewRecord(
            candidate_id=cid,
            field_name="responsible_person",
            approved_value="",
            value_checksum="empty",
            review_state="OPERATOR_APPROVED",
        )
    )
    reg_store.save_field_review(
        FieldReviewRecord(
            candidate_id=cid,
            field_name="descriptions_and_notes",
            approved_value="Operator approved note.",
            value_checksum="chk1",
            review_state="OPERATOR_CORRECTED",
        )
    )

    incoming = _make_record(
        row_number=10,
        company_name="Approved Firm S.r.l.",
        domain="approvedfirm.it",
        tier_hint="C",
        notes="Attempted overwrite of approved note.",
        contact_name="Unverified Name",
        business_topic="BIM Coordination",  # Unreviewed & missing -> safely filled
    )
    importer.import_lead_research_records([incoming])

    reg = reg_store.get_explicit_record(cid)
    assert reg.record_number == 501
    assert reg.priority_level == "A"
    assert reg.provenance_source == "operator_researched"
    assert reg.responsible_person == ""  # Operator-approved empty value preserved
    assert reg.descriptions_and_notes == "Operator approved note."
    assert reg.business_activities == "BIM Coordination"


def test_04_exact_reimport_is_true_noop_with_unchanged_timestamps(env):
    importer: HistoricalImporter = env["importer"]
    db_path: Path = env["db_path"]

    rec = _make_record(
        row_number=3,
        company_name="Idempotent Studio S.r.l.",
        domain="idempotent.bz.it",
        tier_hint="B",
        priority_reason="Consistent priority",
        notes="Consistent note",
        emails=["info@idempotent.bz.it"],
        other_links="https://idempotent.bz.it/about",
    )

    res1 = importer.import_lead_research_records([rec])
    assert res1.companies_created == 1

    with sqlite3.connect(str(db_path)) as conn:
        snap1 = {
            "cc": conn.execute("SELECT first_seen_at, last_seen_at, company_tier FROM candidate_companies WHERE company_domain = 'idempotent.bz.it'").fetchone(),
            "lr": conn.execute("SELECT created_at, updated_at, provenance_source, priority_level FROM lead_register_records WHERE candidate_id = 'cand:domain:idempotent.bz.it'").fetchone(),
            "hi": conn.execute("SELECT imported_at FROM historical_imports WHERE canonical_domain = 'idempotent.bz.it'").fetchone(),
            "ct": conn.execute("SELECT created_at, email_status FROM candidate_contacts WHERE candidate_id = 'cand:domain:idempotent.bz.it'").fetchone(),
        }

    res2 = importer.import_lead_research_records([rec])
    assert res2.companies_created == 0
    assert res2.companies_updated == 0
    assert res2.duplicates_skipped == 1

    with sqlite3.connect(str(db_path)) as conn:
        snap2 = {
            "cc": conn.execute("SELECT first_seen_at, last_seen_at, company_tier FROM candidate_companies WHERE company_domain = 'idempotent.bz.it'").fetchone(),
            "lr": conn.execute("SELECT created_at, updated_at, provenance_source, priority_level FROM lead_register_records WHERE candidate_id = 'cand:domain:idempotent.bz.it'").fetchone(),
            "hi": conn.execute("SELECT imported_at FROM historical_imports WHERE canonical_domain = 'idempotent.bz.it'").fetchone(),
            "ct": conn.execute("SELECT created_at, email_status FROM candidate_contacts WHERE candidate_id = 'cand:domain:idempotent.bz.it'").fetchone(),
        }

    assert snap1 == snap2


def test_05_historical_outreach_and_cold_outreach_guards_preserved(env):
    importer: HistoricalImporter = env["importer"]
    store: CandidateStore = env["store"]

    contacted_rec = _make_record(
        row_number=1,
        company_name="Contacted Firm",
        domain="contacted.bz.it",
        raw_outreach_status="ایمیل ارسال شد",
    )
    initial_rec = _make_record(
        row_number=2,
        company_name="Initial Review Firm",
        domain="initial.bz.it",
        raw_outreach_status="بررسی اولیه",
    )
    dnc_rec = _make_record(
        row_number=3,
        company_name="DNC Firm",
        domain="dnc.bz.it",
        raw_outreach_status="عدم تماس",
    )
    dnc_rec.is_dnc = True

    importer.import_lead_research_records([contacted_rec, initial_rec, dnc_rec])

    c_contacted = store.get_by_domain("contacted.bz.it")
    c_initial = store.get_by_domain("initial.bz.it")
    c_dnc = store.get_by_domain("dnc.bz.it")

    assert c_contacted.cold_outreach_allowed is False
    assert c_contacted.historical_contact_status == "contacted"
    assert c_initial.cold_outreach_allowed is False
    assert c_initial.historical_contact_status == "uncontacted"
    assert c_dnc.cold_outreach_allowed is False
    assert c_dnc.suppressed is True
