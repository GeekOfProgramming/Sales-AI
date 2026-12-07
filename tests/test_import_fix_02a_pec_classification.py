import sqlite3
import pytest

from sales_engine.candidates.candidate_store import (
    CandidateStore,
    PEC_CONTACT_MARKER,
    extract_explicit_pec_emails,
    is_pec_domain,
)
from sales_engine.historical.importer import HistoricalImporter
from sales_engine.leads.register_store import LeadRegisterStore


@pytest.fixture
def env(tmp_path):
    db_path = tmp_path / "import_fix_02a.db"
    store = CandidateStore(db_path=str(db_path))
    reg_store = LeadRegisterStore(db_path=str(db_path))
    reg_store._init_db()
    importer = HistoricalImporter(store=store)
    return {"db_path": db_path, "store": store, "reg_store": reg_store, "importer": importer}


def test_01_explicit_pec_labels_and_mixed_cells(env):
    importer: HistoricalImporter = env["importer"]
    store: CandidateStore = env["store"]
    reg_store: LeadRegisterStore = env["reg_store"]

    bolzano_labelled_samples = [
        ("Studio ProPlan", "proplan.bz", "info@proplan.bz\nPEC: proplan@legalmail.it", "proplan@legalmail.it", "info@proplan.bz"),
        ("Studio Metrica", "studio-metrica.it", "info@studio-metrica.it\nPEC: info@pec.studio-metrica.it", "info@pec.studio-metrica.it", "info@studio-metrica.it"),
        ("Villotti", "villotti.com", "info@villotti.com\nPEC: villotti@pec.it", "villotti@pec.it", "info@villotti.com"),
        ("MC Engineering", "mc-engineering.it", "info@mc-engineering.it\nPEC: info@pec.mc-engineering.it", "info@pec.mc-engineering.it", "info@mc-engineering.it"),
        ("TProjects", "tprojects.it", "info@tprojects.it\nPEC: tprojects@pec.it", "tprojects@pec.it", "info@tprojects.it"),
        ("Studio Goegele", "studio-goegele.it", "info@studio-goegele.it\nPEC: christoph.goegele@cert.ingbz.it", "christoph.goegele@cert.ingbz.it", "info@studio-goegele.it"),
        ("IEBZ", "iebz.it", "info@iebz.it\nPEC: innovative.engineering@pec.cooperdolomiti.it", "innovative.engineering@pec.cooperdolomiti.it", "info@iebz.it"),
        ("3M Engineering", "3m-engineering.it", "info@3m-engineering.it\nPEC: info@pec.3m-engineering.eu", "info@pec.3m-engineering.eu", "info@3m-engineering.it"),
        ("Studio Hesse", "ing-hesse.com", "info@ing-hesse.com\nPEC: markus.hesse@cert.ingbz.it", "markus.hesse@cert.ingbz.it", "info@ing-hesse.com"),
        ("ERGO", "ergo.bz", "info@ergo.bz\nPEC: ergocert@pec.it", "ergocert@pec.it", "info@ergo.bz"),
        ("ICOVER", "icoverspa.it", "info@icoverspa.it | PEC: icoverspa@pec.it (فقط مکاتبات رسمی مجاز)", "icoverspa@pec.it", "info@icoverspa.it"),
    ]

    records = []
    for idx, (cname, dom, cell, pec_em, ord_em) in enumerate(bolzano_labelled_samples, start=2):
        rec = importer._row_to_record(
            {
                "نام و عنوان": cname,
                "وب‌سایت رسمی": f"https://{dom}",
                "ایمیل‌های ارتباطی": cell,
                "وضعیت ارتباط": "بررسی اولیه",
            },
            source_file="bolzano_pec_test.xlsx",
            sheet_name="Batch01",
            row_num=idx,
        )
        assert rec is not None
        assert pec_em in rec.pec_emails
        assert ord_em not in rec.pec_emails
        records.append(rec)

    res = importer.import_lead_research_records(records)
    assert res.companies_created == 11

    for _, dom, _, pec_em, ord_em in bolzano_labelled_samples:
        cid = f"cand:domain:{dom}"
        contacts = {c.work_email: c for c in store.get_contacts_for_candidate(cid)}
        # PEC address preserved as company info, not deleted
        assert pec_em in contacts
        assert ord_em in contacts
        assert contacts[pec_em].is_pec is True
        assert PEC_CONTACT_MARKER in (contacts[pec_em].notes or "")
        assert contacts[ord_em].is_pec is False

        reg = reg_store.get_explicit_record(cid)
        assert pec_em in (reg.contact_email_addresses or "")
        assert ord_em in (reg.contact_email_addresses or "")


def test_02_known_pec_domains_and_false_positives():
    # Established PEC domains (even without explicit PEC label)
    for pec_addr in (
        "studio@pec.it",
        "proplan@legalmail.it",
        "office@arubapec.it",
        "mail@postecert.it",
        "mail@postacert.it",
        "info@pec.3m-engineering.eu",
        "christoph.goegele@cert.ingbz.it",
    ):
        assert is_pec_domain(pec_addr) is True, f"Expected PEC domain for {pec_addr}"

    # Ordinary-email false positives must NOT be classified as PEC
    for ord_addr in (
        "spec@company.it",
        "peck@domain.com",
        "aspect@peculiar.it",
        "info@certifications.it",
        "cert@company.com",
        "pec@company.it",  # local-part 'pec', ordinary domain 'company.it'
    ):
        assert is_pec_domain(ord_addr) is False, f"Unexpected PEC classification for {ord_addr}"

    # Segment isolation on explicit label parser
    extracted = extract_explicit_pec_emails("spec@company.it, PEC: legal@customdomain.it")
    assert extracted == {"legal@customdomain.it"}


def test_03_pec_independent_of_verification_and_persists_across_updates_and_reimport(env):
    importer: HistoricalImporter = env["importer"]
    store: CandidateStore = env["store"]
    db_path: Path = env["db_path"]

    rec1 = importer._row_to_record(
        {
            "نام و عنوان": "ProPlan Studio",
            "وب‌سایت رسمی": "https://proplan.bz",
            "ایمیل‌های ارتباطی": "info@proplan.bz\nPEC: proplan@legalmail.it",
            "توضیحات و یادداشت‌ها": "Row 5 note",
            "وضعیت ارتباط": "ایمیل ارسال شد",
        },
        source_file="pec_persist.xlsx",
        sheet_name="Batch01",
        row_num=5,
    )
    # Duplicate row in same workbook with ordinary-looking label or repeated PEC
    rec2 = importer._row_to_record(
        {
            "نام و عنوان": "ProPlan Studio",
            "وب‌سایت رسمی": "https://proplan.bz",
            "ایمیل‌های ارتباطی": "info@proplan.bz\nPEC: proplan@legalmail.it",
            "توضیحات و یادداشت‌ها": "Row 29 note",
            "وضعیت ارتباط": "ایمیل ارسال شد",
        },
        source_file="pec_persist.xlsx",
        sheet_name="Batch01",
        row_num=29,
    )

    importer.import_lead_research_records([rec1, rec2])
    cid = "cand:domain:proplan.bz"

    # Verify the PEC contact: email_status becomes 'verified', but is_pec MUST remain True
    store.record_contact_verification(
        candidate_id=cid,
        contact_id="contact:proplan@legalmail.it",
        work_email="proplan@legalmail.it",
        evidence_source="manual_test",
    )

    # Also update contact via save_contact without notes: PEC classification must persist
    store.save_contact(
        {
            "contact_id": "contact:proplan@legalmail.it",
            "work_email": "proplan@legalmail.it",
            "email_status": "verified",
            "email_confidence": 100,
        },
        candidate_id=cid,
    )

    contacts = {c.work_email: c for c in store.get_contacts_for_candidate(cid)}
    assert contacts["proplan@legalmail.it"].email_status == "verified"
    assert contacts["proplan@legalmail.it"].is_pec is True
    assert PEC_CONTACT_MARKER in (contacts["proplan@legalmail.it"].notes or "")

    # Exact reimport must be a no-op and preserve both verification and PEC classification
    with sqlite3.connect(str(db_path)) as conn:
        before_ts = conn.execute(
            "SELECT updated_at FROM lead_register_records WHERE candidate_id = ?", (cid,)
        ).fetchone()[0]

    res2 = importer.import_lead_research_records([rec1, rec2])
    assert res2.duplicates_skipped == 2

    with sqlite3.connect(str(db_path)) as conn:
        after_ts = conn.execute(
            "SELECT updated_at FROM lead_register_records WHERE candidate_id = ?", (cid,)
        ).fetchone()[0]
    assert before_ts == after_ts

    contacts_after = {c.work_email: c for c in store.get_contacts_for_candidate(cid)}
    assert contacts_after["proplan@legalmail.it"].email_status == "verified"
    assert contacts_after["proplan@legalmail.it"].is_pec is True
