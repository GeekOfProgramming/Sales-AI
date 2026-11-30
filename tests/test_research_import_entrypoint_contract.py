"""
Authenticated entry-point contract tests for Research Import vs Historical Import.

Covers:
- Web UI Preview -> Review -> Confirm (file-backed staged promotion & in-memory branch)
- Staged database identity & live post-preview exclusion/identity revalidation
- Staged concurrent-modification protection (PRAGMA data_version)
- Operator decision override rejection on strict Research workbooks
- REST API `/api/sales/history/import` Research vs Historical routing & auth
- CLI `sales_engine.discovery_v2.run import-history` (legacy & centralized runtime)
- Authentication, CSRF, and admin/operator role boundaries
"""

from __future__ import annotations

import hmac
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, List, Sequence
import uuid

import openpyxl
import pytest

from backend.sales_ui.router import get_preview_signing_secret
from sales_engine.candidates.candidate_store import CandidateCompany, CandidateStore
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.discovery_v2 import run as discovery_cli
from sales_engine.historical.importer import HistoricalImporter
from sales_engine.leads.register_store import LeadRegisterStore
from tests.support.authenticated_client import open_authenticated_test_client
from tests.support.isolated_subprocess import run_isolated_subprocess


LEAD_RESEARCH_HEADERS = [
    "ردیف",
    "سطح شرکت A B C",
    "دلیل الویت",
    "نام و عنوان",
    "موقعیت جغرافیایی",
    "شماره‌های تماس",
    "موضوع کاری",
    "وب‌سایت رسمی",
    "شخص مسئول / رابط",
    "توضیحات و یادداشت‌ها",
    "لینک آگهی کار",
    "سایر لینک‌ها و راه‌های ارتباطی",
    "ایمیل‌های ارتباطی",
]

HISTORICAL_HEADERS = [
    "Company",
    "Domain",
    "Email",
    "Contact Date",
    "Status",
    "Country",
]


def _write_research_workbook(path: Path, rows: Sequence[Sequence[Any]]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Research"
    ws.append(list(LEAD_RESEARCH_HEADERS))
    for row in rows:
        ws.append(list(row))
    wb.save(path)
    wb.close()
    return path


def _write_historical_workbook(path: Path, rows: Sequence[Sequence[Any]]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Italy"
    ws.append(list(HISTORICAL_HEADERS))
    for row in rows:
        ws.append(list(row))
    wb.save(path)
    wb.close()
    return path


def _make_research_row(
    idx: int,
    *,
    company_name: str,
    website: Optional_str = None,
    emails: Optional_str = None,
    tier: str = "A",
    reason: str = "Strong BIM capability",
    notes: str = "Research notes",
    job_link: str = "https://jobs.example.test/bim",
) -> List[Any]:
    return [
        idx,
        tier,
        reason,
        company_name,
        "Milano, Italy",
        "+39 02 0000000",
        "BIM Modeling",
        website,
        "Marco Rossi",
        notes,
        job_link,
        "https://ref.example.test/profile",
        emails,
    ]


Optional_str = str | None


def _row_counts(db_file: Path) -> dict[str, int]:
    with sqlite3.connect(str(db_file)) as conn:
        return {
            tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            for tbl in (
                "candidate_companies",
                "candidate_contacts",
                "historical_imports",
                "lead_register_records",
            )
        }


def _seed_auth_and_base_records(db_file: Path) -> CandidateStore:
    store = CandidateStore(str(db_file))
    HistoricalImporter(store=store)
    LeadRegisterStore(str(db_file))._init_db()
    excl_store = ExcludedCompaniesStore(str(db_file))
    excl_store._init_db()
    excl_store.exclude_company(
        canonical_domain="excluded-res.example",
        company_name="Excluded Research Srl",
        exclusion_reason="MANUAL_EXCLUSION",
        operator_note="Do not import",
    )

    # Ambiguous duplicate-name candidates (no single unambiguous match)
    store.save_candidate(
        CandidateCompany(
            candidate_id="cand:ambig-1",
            company_name="Ambiguous Studio",
            normalized_company_name="ambiguous studio",
            company_domain="ambiguous-north.example",
            country="Italy",
            cold_outreach_allowed=False,
        )
    )
    store.save_candidate(
        CandidateCompany(
            candidate_id="cand:ambig-2",
            company_name="Ambiguous Studio",
            normalized_company_name="ambiguous studio",
            company_domain="ambiguous-south.example",
            country="Italy",
            cold_outreach_allowed=False,
        )
    )
    # Existing verified domain candidate for domain-conflict test
    store.save_candidate(
        CandidateCompany(
            candidate_id="cand:conflict-existing",
            company_name="Conflict Architects",
            normalized_company_name="conflict architects",
            company_domain="conflict-verified.example",
            country="Italy",
            cold_outreach_allowed=True,
        )
    )
    # Unambiguous existing authorized candidate whose authorization should stay intact
    store.save_candidate(
        CandidateCompany(
            candidate_id="cand:domain:valid-existing.example",
            company_name="Valid Existing Firm",
            normalized_company_name="valid existing firm",
            company_domain="valid-existing.example",
            country="Italy",
            cold_outreach_allowed=True,
        )
    )
    return store


def test_ui_research_workflow_enforces_strict_safety_on_staged_confirm(tmp_path, monkeypatch):
    """
    Covers A, B, C, D, E, H, I, K, O:
    Real authenticated Web UI Preview -> Review -> Confirm enforces strict Research Import
    across staged SQLite clone + promotion without mocking HistoricalImporter.
    """
    db_file = tmp_path / "ui_research_staged.db"
    wb_path = tmp_path / "synthetic_lead_research.xlsx"
    _write_research_workbook(
        wb_path,
        [
            _make_research_row(1, company_name="New Research Studio", website="https://new-research.example", emails="info@new-research.example"),
            _make_research_row(2, company_name="Excluded Research Srl", website="excluded-res.example", emails="skip@excluded-res.example"),
            _make_research_row(3, company_name="Ambiguous Studio", website=None, emails="ambig@ambiguous.example"),
            _make_research_row(4, company_name="Conflict Architects", website="conflict-other.example", emails="bad@conflict-other.example"),
            _make_research_row(5, company_name="Valid Existing Firm", website="valid-existing.example", emails="team@valid-existing.example"),
        ],
    )
    _seed_auth_and_base_records(db_file)
    monkeypatch.setenv("SALESAI_ALLOWED_IMPORT_ROOT", str(tmp_path.resolve()))
    monkeypatch.setenv("PREVIEW_SIGNING_SECRET", "qa_entrypoint_preview_secret_32bytes_long!")

    counts_before = _row_counts(db_file)

    with open_authenticated_test_client(db_file, role="admin") as session:
        headers = session.csrf_headers({"Accept": "application/json", "Referer": "http://testserver/sales/sources"})

        # H. Preview executes without mutating DB
        with open(wb_path, "rb") as fh:
            prev_resp = session.client.post(
                "/sales/sources/import-history/preview",
                files={"file": (wb_path.name, fh, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                data=session.csrf_form(),
                headers=headers,
            )
        assert prev_resp.status_code == 200, prev_resp.text
        pdata = prev_resp.json()
        assert pdata["is_lead_research"] is True
        assert pdata["excluded_dnc_count"] == 1
        assert pdata["ambiguous_unresolved_count"] == 2
        assert pdata["new_candidate_proposals"] == 1
        assert pdata["existing_candidate_matches"] == 1
        assert _row_counts(db_file) == counts_before

        staged_upload_path = Path(pdata["file_path"])
        try:
            # K. Tampered preview token is rejected
            bad_tok_resp = session.client.post(
                "/sales/sources/import-history/confirm",
                data=session.csrf_form({
                    "file_path": pdata["file_path"],
                    "file_hash": pdata["file_hash"],
                    "preview_token": "0" * 64,
                }),
                headers=headers,
            )
            assert bad_tok_resp.status_code == 400
            assert _row_counts(db_file) == counts_before

            # O. Unsupported operator_decisions override cannot bypass strict Research rules
            bypass_decisions = json.dumps([
                {
                    "sheet_name": "Research",
                    "row_number": 5,
                    "company_name": "Conflict Architects",
                    "decision_type": "QUARANTINE_NO_PRIMARY",
                }
            ])
            override_resp = session.client.post(
                "/sales/sources/import-history/confirm",
                data=session.csrf_form({
                    "file_path": pdata["file_path"],
                    "file_hash": pdata["file_hash"],
                    "preview_token": pdata["preview_token"],
                    "operator_decisions_json": bypass_decisions,
                }),
                headers=headers,
            )
            assert override_resp.status_code == 400
            assert _row_counts(db_file) == counts_before

            # A. Confirm valid Preview -> staged import -> promotion
            conf_resp = session.client.post(
                "/sales/sources/import-history/confirm",
                data=session.csrf_form({
                    "file_path": pdata["file_path"],
                    "file_hash": pdata["file_hash"],
                    "preview_token": pdata["preview_token"],
                }),
                headers=headers,
            )
            assert conf_resp.status_code == 200, conf_resp.text
            cdata = conf_resp.json()
            assert cdata["status"] == "completed"
            assert cdata["companies_created"] == 1

            # Verify stored SQLite truth (B, C, D, E)
            with sqlite3.connect(str(db_file)) as conn:
                conn.row_factory = sqlite3.Row
                all_cands = conn.execute("SELECT candidate_id, company_domain, cold_outreach_allowed FROM candidate_companies").fetchall()
                by_id = {r["candidate_id"]: r for r in all_cands}

                assert len(all_cands) == counts_before["candidate_companies"] + 1
                assert "cand:domain:new-research.example" in by_id
                assert by_id["cand:domain:new-research.example"]["cold_outreach_allowed"] == 0
                assert by_id["cand:domain:valid-existing.example"]["cold_outreach_allowed"] == 1
                assert by_id["cand:conflict-existing"]["company_domain"] == "conflict-verified.example"
                assert conn.execute(
                    "SELECT COUNT(*) FROM candidate_companies WHERE company_domain = 'excluded-res.example'"
                ).fetchone()[0] == 0
                assert conn.execute(
                    "SELECT COUNT(*) FROM candidate_companies WHERE company_domain = 'conflict-other.example'"
                ).fetchone()[0] == 0

            # I. Repeated confirmation cannot create duplicate candidates
            conf2 = session.client.post(
                "/sales/sources/import-history/confirm",
                data=session.csrf_form({
                    "file_path": pdata["file_path"],
                    "file_hash": pdata["file_hash"],
                    "preview_token": pdata["preview_token"],
                }),
                headers=headers,
            )
            assert conf2.status_code == 200, conf2.text
            assert conf2.json()["companies_created"] == 0
            assert _row_counts(db_file)["candidate_companies"] == counts_before["candidate_companies"] + 1
        finally:
            if staged_upload_path.exists():
                staged_upload_path.unlink()


def test_ui_post_preview_exclusion_and_identity_conflict_revalidated(tmp_path, monkeypatch):
    """
    Covers F, G: Exclusion or ambiguous identity introduced AFTER preview is revalidated
    during staged UI confirmation and blocks creation cleanly.
    """
    db_file = tmp_path / "ui_revalidate.db"
    wb_path = tmp_path / "late_changes_research.xlsx"
    _write_research_workbook(
        wb_path,
        [
            _make_research_row(1, company_name="Become Excluded Firm", website="become-excl.example"),
            _make_research_row(2, company_name="Become Ambiguous Studio", website=None),
        ],
    )
    store = CandidateStore(str(db_file))
    LeadRegisterStore(str(db_file))._init_db()
    excl_store = ExcludedCompaniesStore(str(db_file))
    excl_store._init_db()

    monkeypatch.setenv("SALESAI_ALLOWED_IMPORT_ROOT", str(tmp_path.resolve()))
    monkeypatch.setenv("PREVIEW_SIGNING_SECRET", "qa_entrypoint_preview_secret_32bytes_long!")

    with open_authenticated_test_client(db_file, role="operator") as session:
        headers = session.csrf_headers({"Accept": "application/json", "Referer": "http://testserver/sales/sources"})
        prev_resp = session.client.post(
            "/sales/sources/import-history/preview",
            data=session.csrf_form({"file_path": str(wb_path)}),
            headers=headers,
        )
        assert prev_resp.status_code == 200
        pdata = prev_resp.json()
        assert pdata["new_candidate_proposals"] == 2

        # Operator excludes row 1 and introduces 2 conflicting-name candidates for row 2 AFTER preview
        excl_store.exclude_company(canonical_domain="become-excl.example", company_name="Become Excluded Firm")
        store.save_candidate(CandidateCompany(
            candidate_id="cand:late-ambig-1",
            company_name="Become Ambiguous Studio",
            normalized_company_name="become ambiguous studio",
            company_domain="ba-1.example",
            country="Italy",
        ))
        store.save_candidate(CandidateCompany(
            candidate_id="cand:late-ambig-2",
            company_name="Become Ambiguous Studio",
            normalized_company_name="become ambiguous studio",
            company_domain="ba-2.example",
            country="Italy",
        ))

        conf_resp = session.client.post(
            "/sales/sources/import-history/confirm",
            data=session.csrf_form({
                "file_path": pdata["file_path"],
                "file_hash": pdata["file_hash"],
                "preview_token": pdata["preview_token"],
            }),
            headers=headers,
        )
        assert conf_resp.status_code == 200, conf_resp.text
        assert conf_resp.json()["companies_created"] == 0

        with sqlite3.connect(str(db_file)) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM candidate_companies WHERE company_domain = 'become-excl.example'"
            ).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM candidate_companies").fetchone()[0] == 2


def test_ui_historical_workbook_preserves_import_new_02_and_auth_csrf_role_contracts(tmp_path, monkeypatch):
    """
    Covers J, L, M, N:
    - Ordinary historical workbook keeps IMPORT-NEW-02 uncontacted outreach default (cold_outreach_allowed=1)
      and rejects unauthenticated / missing-CSRF requests.
    - Role separation: operator user can confirm imports, while admin-only reconciliation endpoint denies operator.
    """
    db_file = tmp_path / "ui_hist_and_auth.db"
    wb_path = tmp_path / "ordinary_historical.xlsx"
    _write_historical_workbook(
        wb_path,
        [
            ["Ordinary Studio Srl", "ordinary-hist.example", "info@ordinary-hist.example", None, "بررسی اولیه", "Italy"],
        ],
    )
    monkeypatch.setenv("SALESAI_ALLOWED_IMPORT_ROOT", str(tmp_path.resolve()))
    monkeypatch.setenv("PREVIEW_SIGNING_SECRET", "qa_entrypoint_preview_secret_32bytes_long!")

    # L. Unauthenticated request denied with 401
    with open_authenticated_test_client(db_file, role="admin", provision_user=True, login=False) as unauth:
        resp_unauth = unauth.client.post(
            "/sales/sources/import-history/preview",
            data={"file_path": str(wb_path)},
            headers={"Accept": "application/json", "Referer": "http://testserver/sales/sources"},
        )
        assert resp_unauth.status_code == 401

    # M, N, J. Authenticated operator session: missing CSRF rejected (403); valid confirm imports historical with cold_outreach_allowed=1; admin route denied (403)
    with open_authenticated_test_client(db_file, role="operator") as session:
        headers_ok = session.csrf_headers({"Accept": "application/json", "Referer": "http://testserver/sales/sources"})

        bad_csrf = session.client.post(
            "/sales/sources/import-history/preview",
            data={"file_path": str(wb_path)},
            headers={"x-csrf-token": "wrong_csrf", "Accept": "application/json", "Referer": "http://testserver/sales/sources"},
        )
        assert bad_csrf.status_code == 403

        # Admin-only reconciliation correction endpoint still rejects non-admin operator (role boundary preserved)
        admin_only_resp = session.client.post(
            "/sales/historical-emails/999/correct",
            data=session.csrf_form({"action": "preserve", "reason": "role check"}),
            headers=headers_ok,
        )
        assert admin_only_resp.status_code == 403

        prev_resp = session.client.post(
            "/sales/sources/import-history/preview",
            data=session.csrf_form({"file_path": str(wb_path)}),
            headers=headers_ok,
        )
        assert prev_resp.status_code == 200
        pdata = prev_resp.json()
        assert pdata["is_lead_research"] is False

        conf_resp = session.client.post(
            "/sales/sources/import-history/confirm",
            data=session.csrf_form({
                "file_path": pdata["file_path"],
                "file_hash": pdata["file_hash"],
                "preview_token": pdata["preview_token"],
            }),
            headers=headers_ok,
        )
        assert conf_resp.status_code == 200, conf_resp.text
        assert conf_resp.json()["companies_created"] == 1

    with sqlite3.connect(str(db_file)) as conn:
        allowed = conn.execute(
            "SELECT cold_outreach_allowed FROM candidate_companies WHERE company_domain = 'ordinary-hist.example'"
        ).fetchone()[0]
    assert allowed == 1


def test_ui_confirm_in_memory_branch_and_staging_concurrency_abort(tmp_path, monkeypatch):
    """
    Covers:
    - In-memory CandidateStore branch of confirm_historical_import_action enforces strict Research policy.
    - Staged promotion detects concurrent live DB exclusion modifications and aborts cleanly (409/500 rollback) without overwriting live DB.
    """
    db_file = tmp_path / "ui_concurrency_branch.db"
    wb_path = tmp_path / "inmem_research.xlsx"
    _write_research_workbook(
        wb_path,
        [
            _make_research_row(1, company_name="Mem Research Studio", website="mem-research.example"),
        ],
    )
    monkeypatch.setenv("SALESAI_ALLOWED_IMPORT_ROOT", str(tmp_path.resolve()))
    monkeypatch.setenv("PREVIEW_SIGNING_SECRET", "qa_entrypoint_preview_secret_32bytes_long!")

    # 1. Staged concurrency protection: live DB modified via separate connection before promotion commits
    store = CandidateStore(str(db_file))
    ExcludedCompaniesStore(str(db_file))._init_db()
    with open_authenticated_test_client(db_file, role="admin") as session:
        headers = session.csrf_headers({"Accept": "application/json", "Referer": "http://testserver/sales/sources"})
        prev_resp = session.client.post(
            "/sales/sources/import-history/preview",
            data=session.csrf_form({"file_path": str(wb_path)}),
            headers=headers,
        )
        assert prev_resp.status_code == 200
        pdata = prev_resp.json()

        orig_import_research = HistoricalImporter.import_lead_research_records

        def concurrent_mutating_import(self, recs, **kw):
            # Simulate concurrent external connection excluding this company after staging clone took initial data_version
            ext_excl = ExcludedCompaniesStore(str(db_file))
            ext_excl.exclude_company(canonical_domain="mem-research.example", company_name="Mem Research Studio")
            return orig_import_research(self, recs, **kw)

        monkeypatch.setattr(HistoricalImporter, "import_lead_research_records", concurrent_mutating_import)
        conf_resp = session.client.post(
            "/sales/sources/import-history/confirm",
            data=session.csrf_form({
                "file_path": pdata["file_path"],
                "file_hash": pdata["file_hash"],
                "preview_token": pdata["preview_token"],
            }),
            headers=headers,
        )
        monkeypatch.setattr(HistoricalImporter, "import_lead_research_records", orig_import_research)
        assert conf_resp.status_code == 500
        assert "rolled back" in conf_resp.json()["detail"].lower()

        with sqlite3.connect(str(db_file)) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM candidate_companies WHERE company_domain = 'mem-research.example'"
            ).fetchone()[0] == 0

    # 2. In-memory DB branch (store.db_path == ':memory:') fails closed for strict Research Import in both Preview and Confirm
    mem_store = CandidateStore(":memory:")
    # FastAPI TestClient executes async endpoints on a worker threadpool; allow same in-memory SQLite handle across threads in test fixture
    mem_store._mem_conn.close()
    mem_store._mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
    mem_store._mem_conn.row_factory = sqlite3.Row
    mem_store._mem_conn.execute("PRAGMA foreign_keys = ON")
    mem_store._init_db()
    HistoricalImporter(store=mem_store)
    with open_authenticated_test_client(db_file, role="admin") as session:
        import backend.sales_ui.router as router_mod
        orig_get_svcs = router_mod.get_console_services
        real_svcs = orig_get_svcs()
        monkeypatch.setattr(
            router_mod,
            "get_console_services",
            lambda **kw: {**real_svcs, "cand_store": mem_store},
        )
        headers = session.csrf_headers({"Accept": "application/json", "Referer": "http://testserver/sales/sources"})

        # Preview fails closed with HTTP 400
        prev_resp = session.client.post(
            "/sales/sources/import-history/preview",
            data=session.csrf_form({"file_path": str(wb_path)}),
            headers=headers,
        )
        assert prev_resp.status_code == 400
        assert "file-backed" in prev_resp.json()["detail"].lower()

        # Even with a valid signed preview token computed beforehand, confirm fails closed with HTTP 400 and zero writes
        resolved_wb = wb_path.resolve()
        wb_hash = hashlib.sha256(resolved_wb.read_bytes()).hexdigest()
        token_payload = f"{str(resolved_wb)}:{wb_hash}:"
        preview_tok = hmac.new(get_preview_signing_secret(), token_payload.encode(), hashlib.sha256).hexdigest()

        conf_resp = session.client.post(
            "/sales/sources/import-history/confirm",
            data=session.csrf_form({
                "file_path": str(resolved_wb),
                "file_hash": wb_hash,
                "preview_token": preview_tok,
            }),
            headers=headers,
        )
        assert conf_resp.status_code == 400
        assert "file-backed" in conf_resp.json()["detail"].lower()
        assert mem_store.get_by_domain("mem-research.example") is None
        assert len(mem_store.list_candidates()) == 0
    mem_store._mem_conn.close()


def test_rest_api_history_import_enforces_strict_research_and_preserves_historical(tmp_path):
    """
    Verifies POST /api/sales/history/import:
    - Requires authentication
    - Detects Lead Research workbooks server-side and applies strict Research Import policy
    - Preserves ordinary Historical workbooks with IMPORT-NEW-02 behavior
    """
    db_file = tmp_path / "rest_api_import.db"
    _seed_auth_and_base_records(db_file)

    repo_data_dir = Path(__file__).resolve().parent.parent / "data"
    repo_data_dir.mkdir(exist_ok=True)
    token = uuid.uuid4().hex[:8]
    research_xlsx = repo_data_dir / f"qa_rest_research_{token}.xlsx"
    historical_xlsx = repo_data_dir / f"qa_rest_historical_{token}.xlsx"

    try:
        _write_research_workbook(
            research_xlsx,
            [
                _make_research_row(1, company_name="API New Research", website="api-new-res.example"),
                _make_research_row(2, company_name="Excluded Research Srl", website="excluded-res.example"),
                _make_research_row(3, company_name="Ambiguous Studio", website=None),
            ],
        )
        _write_historical_workbook(
            historical_xlsx,
            [
                ["API Historical Firm", "api-hist.example", "info@api-hist.example", None, "بررسی اولیه", "Italy"],
            ],
        )

        # Unauthenticated rejected before processing
        with open_authenticated_test_client(db_file, role="admin", provision_user=True, login=False) as unauth:
            r_unauth = unauth.client.post("/api/sales/history/import", json={"file_path": str(research_xlsx)})
            assert r_unauth.status_code == 401

        with open_authenticated_test_client(db_file, role="admin", centralized=True) as session:
            r_res = session.client.post("/api/sales/history/import", json={"file_path": str(research_xlsx)})
            assert r_res.status_code == 200, r_res.text
            rdata = r_res.json()
            assert rdata["companies_created"] == 1
            assert rdata["duplicates_skipped"] == 2

            r_hist = session.client.post("/api/sales/history/import", json={"file_path": str(historical_xlsx)})
            assert r_hist.status_code == 200, r_hist.text
            assert r_hist.json()["companies_created"] == 1

        with sqlite3.connect(str(db_file)) as conn:
            res_allowed = conn.execute(
                "SELECT cold_outreach_allowed FROM candidate_companies WHERE company_domain = 'api-new-res.example'"
            ).fetchone()[0]
            hist_allowed = conn.execute(
                "SELECT cold_outreach_allowed FROM candidate_companies WHERE company_domain = 'api-hist.example'"
            ).fetchone()[0]
            excl_count = conn.execute(
                "SELECT COUNT(*) FROM candidate_companies WHERE company_domain = 'excluded-res.example'"
            ).fetchone()[0]

        assert res_allowed == 0
        assert hist_allowed == 1
        assert excl_count == 0
    finally:
        for p in (research_xlsx, historical_xlsx):
            if p.exists():
                p.unlink()


def test_cli_import_history_enforces_strict_research_in_legacy_and_centralized_modes(tmp_path, monkeypatch):
    """
    Verifies discovery_v2/run.py import-history CLI:
    - Enforces strict Research Import for recognized Lead Research workbooks
    - Preserves historical IMPORT-NEW-02 behavior for ordinary workbooks
    - Works in both legacy-default in-process mode and isolated subprocess centralized runtime
    """
    # 1. Legacy mode (in-process CLI with explicit --db)
    legacy_db = tmp_path / "cli_legacy.db"
    _seed_auth_and_base_records(legacy_db)
    research_xlsx = tmp_path / "cli_research.xlsx"
    historical_xlsx = tmp_path / "cli_historical.xlsx"
    _write_research_workbook(
        research_xlsx,
        [
            _make_research_row(1, company_name="CLI Research Firm", website="cli-res.example"),
            _make_research_row(2, company_name="Excluded Research Srl", website="excluded-res.example"),
            _make_research_row(3, company_name="Conflict Architects", website="conflict-cli.example"),
        ],
    )
    _write_historical_workbook(
        historical_xlsx,
        [
            ["CLI Historical Firm", "cli-hist.example", "info@cli-hist.example", None, "بررسی اولیه", "Italy"],
        ],
    )

    rc1 = discovery_cli.main(["--db", str(legacy_db), "import-history", "--file", str(research_xlsx)])
    rc2 = discovery_cli.main(["--db", str(legacy_db), "import-history", "--file", str(historical_xlsx)])
    assert rc1 == 0
    assert rc2 == 0

    with sqlite3.connect(str(legacy_db)) as conn:
        assert conn.execute(
            "SELECT cold_outreach_allowed FROM candidate_companies WHERE company_domain = 'cli-res.example'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT cold_outreach_allowed FROM candidate_companies WHERE company_domain = 'cli-hist.example'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM candidate_companies WHERE company_domain = 'excluded-res.example'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM candidate_companies WHERE company_domain = 'conflict-cli.example'"
        ).fetchone()[0] == 0

    # 2. Centralized runtime composition in isolated subprocess (matching production singleton/runtime guards)
    central_db = tmp_path / "cli_centralized.db"
    _seed_auth_and_base_records(central_db)
    script = (
        "from sales_engine.db_resolver import ResolutionPolicy; "
        "from sales_engine.db_runtime import resolve_database_runtime_config; "
        "from sales_engine.discovery_v2 import run as cli_run; "
        f"cfg = resolve_database_runtime_config(db_path={str(central_db)!r}, policy=ResolutionPolicy.CENTRALIZED_OPERATIONAL, env={{}}); "
        f"rc = cli_run.main(['--db', {str(central_db)!r}, 'import-history', '--file', {str(research_xlsx)!r}], runtime_config=cfg); "
        "assert rc == 0"
    )
    repo_copy_root = Path(__file__).resolve().parent.parent
    proc = run_isolated_subprocess(
        [sys.executable, "-c", script],
        isolated_db_path=central_db,
        trusted_dir=tmp_path,
        extra_env={"PYTHONPATH": str(repo_copy_root)},
        cwd=str(repo_copy_root),
        check=True,
    )
    assert proc.returncode == 0
    with sqlite3.connect(str(central_db)) as conn:
        assert conn.execute(
            "SELECT cold_outreach_allowed FROM candidate_companies WHERE company_domain = 'cli-res.example'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM candidate_companies WHERE company_domain = 'excluded-res.example'"
        ).fetchone()[0] == 0
