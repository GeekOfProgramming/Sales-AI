"""
tests/test_flow_03_early_release_e2e.py

QA-01E Synthetic End-to-End Acceptance Test for EARLY-RELEASE-01A:
Research and Immediate Manual Webmail Outreach.

Verifies one connected offline workflow across all production layers:
1. Real operator authentication, CSRF, same-origin protection, and anonymous denial.
2. Three company intake paths (mocked Brave discovery, manual entry, synthetic Excel
   preview/confirm), cross-intake deduplication, exclusion registry, and DNC controls.
3. Bounded website Crawl (mocked at DNS + urllib transport boundary) and durable
   ResearchSnapshotStore persistence.
4. Existing Gemini Research orchestration (mocked at httpx OpenAIProvider transport
   boundary) with server-minted analysis auth token, grounding, and budget accounting.
5. 13-field Research Review, operator approval, finalization into Lead Register,
   and zero unintended re-calls on view reopen.
6. Qualified Leads transition and suitability approval (preserving exclusion/DNC blocks).
7. Candidate/ReviewStore manual drafting and operator approval with zero automatic
   dispatch or fabricated sent history.
8. Real isolated Chromium browser verification of Copy Subject & Copy Email Body
   controls via an isolated in-page clipboard sink (never touching host clipboard),
   with real form login and loopback-only network restrictions.
9. Synthetic operator-confirmed external send (log-manual-send), durable two-stage
   persistence, historical outreach, and idempotent retry protection.
10. Duplicate cold-outreach prevention on the contacted candidate while preserving
    eligibility of an unrelated control candidate.
11. Fresh subprocess restart verification against the exact same disposable SQLite
    and ResearchSnapshotStore databases.
"""

from __future__ import annotations

import email.message
import hashlib
import io
import json
from pathlib import Path
import re
import socket
import sqlite3
import sys
import urllib.parse
import urllib.request

import httpx
import openpyxl
import pytest
from playwright.sync_api import sync_playwright

from backend.sales_ui.router import (
    evaluate_candidate_readiness,
    get_console_services,
    is_candidate_qualified_lead,
)
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.research.research_store import ResearchSnapshotStore
from sales_engine.sending.outbound_queue_store import OutboundQueueStore
from tests.support.authenticated_client import open_authenticated_test_client
from tests.support.browser_isolation import (
    open_isolated_chromium_context,
    run_loopback_asgi_server,
)
from tests.support.isolated_subprocess import run_isolated_subprocess


# Reserved RFC 2606 .example domains — never contacted on the real internet
PRIMARY_DOMAIN = "nordic-bim-alpha.example"
PRIMARY_CID = f"cand:domain:{PRIMARY_DOMAIN}"
PRIMARY_EMAIL = f"info@{PRIMARY_DOMAIN}"

EXCLUDED_DOMAIN = "excluded-studio-ctrl.example"
EXCLUDED_CID = f"cand:domain:{EXCLUDED_DOMAIN}"

MANUAL_CTRL_DOMAIN = "beta-manual-ctrl.example"
MANUAL_CTRL_CID = f"cand:domain:{MANUAL_CTRL_DOMAIN}"

EXCEL_ELIGIBLE_DOMAIN = "gamma-excel-ctrl.example"
EXCEL_ELIGIBLE_CID = f"cand:domain:{EXCEL_ELIGIBLE_DOMAIN}"

EXCEL_DNC_DOMAIN = "delta-dnc-ctrl.example"
EXCEL_DNC_CID = f"cand:domain:{EXCEL_DNC_DOMAIN}"


class _FakeHttpResponse:
    """Minimal urllib response adapter for deterministic offline website crawl."""

    def __init__(self, body: bytes, *, url: str, status: int = 200, content_type: str = "text/html; charset=utf-8"):
        self._buf = io.BytesIO(body)
        self.url = url
        self.status = status
        self.headers = email.message.Message()
        self.headers["Content-Type"] = content_type

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def geturl(self) -> str:
        return self.url

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._buf.close()
        return False


def _build_synthetic_excel_workbook(wb_path: Path) -> Path:
    """Create a small synthetic Excel workbook with eligible, DNC, and overlapping rows."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Veneto"
    ws.append([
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
        "وضعیت ارتباط",
        "ارسال کننده",
        "تاریخ آخرین تغییر",
        "تاریخ ارسال ایمیل",
        "تاریخ پیگیری",
        "تاریخ پاسخدهی",
        "یادداشت‌های پیگیری",
    ])
    # 1. Eligible new company from Excel
    ws.append([
        1, "A", "High BIM fit", "Gamma Excel Studio S.r.l.", "Padova, Italy",
        "+39 049 777001", "Structural BIM", f"https://{EXCEL_ELIGIBLE_DOMAIN}/",
        "Ing. Marco Verdi", "Imported via QA-01E Excel", None, None,
        f"studio@{EXCEL_ELIGIBLE_DOMAIN}", "بررسی اولیه", None, "2026-11-10",
        None, None, None, None,
    ])
    # 2. Prior-contact / DNC control company from Excel
    ws.append([
        2, "B", "Opted out", "Delta Prior Contact Studio", "Verona, Italy",
        "+39 045 777002", "MEP Engineering", f"https://{EXCEL_DNC_DOMAIN}/",
        "Ing. Lucia Neri", "Previously contacted and opted out", None, None,
        f"contact@{EXCEL_DNC_DOMAIN}", "ایمیل ارسال شد", "info@pybim.com", "2026-10-20",
        "2026-10-19 10:00:00", None, None, "Do not send cold outreach again",
    ])
    # 3. Overlapping company already discovered via Brave (deduplication check)
    ws.append([
        3, "A", "Duplicate overlap check", "Nordic BIM Alpha Studio", "Padova, Italy",
        "+39 049 5550199", "Architectural BIM", f"https://{PRIMARY_DOMAIN}/",
        "Ing. Elena Bianchi", "Excel overlap row", None, None,
        PRIMARY_EMAIL, "بررسی اولیه", None, "2026-11-11",
        None, None, None, None,
    ])
    wb.save(str(wb_path))
    wb.close()
    return wb_path


def _build_synthetic_gemini_13_fields_payload() -> dict:
    """Grounded 13-field JSON matching LEAD_REGISTER_13_FIELDS_SCHEMA."""
    home_url = f"https://{PRIMARY_DOMAIN}/"
    contact_url = f"https://{PRIMARY_DOMAIN}/contatti"
    about_url = f"https://{PRIMARY_DOMAIN}/about"
    return {
        "company_name": {
            "value": "Nordic BIM Alpha Studio",
            "source_url": home_url,
            "evidence_excerpt": "Nordic BIM Alpha Studio - Architectural BIM Coordination",
            "confidence": 0.98,
            "is_hypothesis": False,
        },
        "legal_identity": {
            "value": "Nordic BIM Alpha Studio S.r.l.",
            "source_url": contact_url,
            "evidence_excerpt": "Nordic BIM Alpha Studio S.r.l. - P.IVA 01234567890",
            "confidence": 0.95,
            "is_hypothesis": False,
        },
        "geographic_location": {
            "value": "Via Roma 12, Padova, Italy",
            "source_url": contact_url,
            "evidence_excerpt": "Sede: Via Roma 12, Padova, Italy",
            "confidence": 0.96,
            "is_hypothesis": False,
        },
        "telephone_numbers": {
            "value": "+39 049 5550199",
            "source_url": contact_url,
            "evidence_excerpt": "Tel: +39 049 5550199",
            "confidence": 0.95,
            "is_hypothesis": False,
        },
        "business_activities": {
            "value": "Architectural BIM coordination, Revit automation, and digital twin consulting",
            "source_url": about_url,
            "evidence_excerpt": "Architectural BIM coordination, Revit automation, and digital twin consulting",
            "confidence": 0.97,
            "is_hypothesis": False,
        },
        "official_website": {
            "value": home_url,
            "source_url": home_url,
            "evidence_excerpt": f"Official Website: {home_url}",
            "confidence": 0.99,
            "is_hypothesis": False,
        },
        "responsible_person": {
            "value": "Ing. Elena Bianchi",
            "source_url": about_url,
            "evidence_excerpt": "BIM Director: Ing. Elena Bianchi",
            "confidence": 0.94,
            "is_hypothesis": False,
        },
        "descriptions_and_notes": {
            "value": "European BIM architecture studio active in Revit and IFC workflows.",
            "source_url": home_url,
            "evidence_excerpt": "European BIM architecture studio active in Revit and IFC workflows.",
            "confidence": 0.92,
            "is_hypothesis": False,
        },
        "job_advertisement_links": {
            "value": "Not Found",
            "source_url": home_url,
            "evidence_excerpt": "",
            "confidence": 0.5,
            "is_hypothesis": False,
        },
        "other_links_and_references": {
            "value": contact_url,
            "source_url": contact_url,
            "evidence_excerpt": f"Contact Page: {contact_url}",
            "confidence": 0.9,
            "is_hypothesis": False,
        },
        "contact_email_addresses": {
            "value": PRIMARY_EMAIL,
            "source_url": contact_url,
            "evidence_excerpt": f"Email: {PRIMARY_EMAIL}",
            "confidence": 0.99,
            "is_hypothesis": False,
        },
        "priority_level": {
            "value": "A",
            "source_url": about_url,
            "evidence_excerpt": "Architectural BIM coordination and Revit automation",
            "confidence": 0.95,
            "is_hypothesis": False,
        },
        "priority_rationale": {
            "value": "Strong BIM coordination and Revit automation fit in target European market.",
            "source_url": about_url,
            "evidence_excerpt": "Architectural BIM coordination, Revit automation, and digital twin consulting",
            "confidence": 0.95,
            "is_hypothesis": False,
        },
    }


def test_qa01e_complete_early_release_research_to_manual_outreach_e2e(tmp_path, monkeypatch):
    """
    Connected offline Early Release E2E workflow:
    Auth -> 3 Intake Paths + Dedup/Exclusion/DNC -> Website Crawl + Snapshot ->
    Gemini Analysis -> 13-Field Evidence Review & Finalize -> Qualified Leads ->
    Candidate/ReviewStore Manual Draft -> Browser Copy Controls ->
    Synthetic Manual-Send Confirmation + Idempotency -> Duplicate Cold-Outreach Block ->
    Fresh Subprocess Restart Persistence Verification.
    """
    primary_db = tmp_path / "qa01e_primary.db"
    research_cache_db = tmp_path / "qa01e_research_cache.sqlite3"
    secrets_dir = tmp_path / "qa01e_secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("SALES_OUTREACH_DB", str(primary_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(primary_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(primary_db))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(research_cache_db))
    monkeypatch.setenv("SALESAI_API_SECRETS_DIR", str(secrets_dir))
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    monkeypatch.setenv("SMTP_FROM_EMAIL", "info@pybim.com")
    monkeypatch.setenv("SMTP_ALLOWED_SENDERS", "info@pybim.com,info@pybim.it")
    monkeypatch.setenv("SMTP_FROM_NAME", "pyBIM Team")
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "synthetic-brave-key-qa01e")
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-gemini-key-qa01e")

    boundary_calls = {
        "brave": 0,
        "crawl": 0,
        "gemini": 0,
    }

    # --- Mock 1: Lowest external transport boundary for Brave Search (httpx.AsyncClient.get) ---
    orig_async_get = httpx.AsyncClient.get

    async def _mock_brave_async_get(self, url, *args, **kwargs):
        url_str = str(url)
        if "api.search.brave.com" in url_str:
            boundary_calls["brave"] += 1
            payload = {
                "web": {
                    "results": [
                        {
                            "title": "Nordic BIM Alpha Studio - Architectural BIM Coordination",
                            "url": f"https://{PRIMARY_DOMAIN}/",
                            "description": "European BIM coordination and Revit automation studio in Padova, Italy.",
                        },
                        {
                            "title": "Excluded Studio Control - Generic Vendor",
                            "url": f"https://{EXCLUDED_DOMAIN}/",
                            "description": "Control company to verify exclusion registry enforcement.",
                        },
                    ]
                }
            }
            return httpx.Response(
                200,
                json=payload,
                request=httpx.Request("GET", url_str),
            )
        raise AssertionError(f"Unexpected external AsyncClient.get call blocked in QA-01E: {url_str}")

    monkeypatch.setattr(httpx.AsyncClient, "get", _mock_brave_async_get)

    # --- Mock 2: Lowest external boundaries for Website Crawl (DNS + urllib transport) ---
    orig_getaddrinfo = socket.getaddrinfo

    def _mock_getaddrinfo(host, port, *args, **kwargs):
        clean_host = (host or "").lower().rstrip(".")
        if clean_host in {PRIMARY_DOMAIN, f"www.{PRIMARY_DOMAIN}"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))]
        return orig_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _mock_getaddrinfo)

    synthetic_pages = {
        f"https://{PRIMARY_DOMAIN}/": (
            f"<html><head><title>Nordic BIM Alpha Studio</title></head><body>"
            f"<h1>Nordic BIM Alpha Studio - Architectural BIM Coordination</h1>"
            f"<p>Official Website: https://{PRIMARY_DOMAIN}/</p>"
            f"<p>European BIM architecture studio active in Revit and IFC workflows.</p>"
            f"<a href='/about'>About Us</a> <a href='/contatti'>Contatti</a>"
            f"</body></html>"
        ).encode("utf-8"),
        f"https://{PRIMARY_DOMAIN}/about": (
            f"<html><head><title>About Nordic BIM Alpha</title></head><body>"
            f"<h1>About Nordic BIM Alpha Studio</h1>"
            f"<p>Architectural BIM coordination, Revit automation, and digital twin consulting.</p>"
            f"<p>BIM Director: Ing. Elena Bianchi</p>"
            f"</body></html>"
        ).encode("utf-8"),
        f"https://{PRIMARY_DOMAIN}/contatti": (
            f"<html><head><title>Contatti - Nordic BIM Alpha Studio</title></head><body>"
            f"<h1>Contatti</h1>"
            f"<p>Contact Page: https://{PRIMARY_DOMAIN}/contatti</p>"
            f"<p>Nordic BIM Alpha Studio S.r.l. - P.IVA 01234567890</p>"
            f"<p>Sede: Via Roma 12, Padova, Italy</p>"
            f"<p>Tel: +39 049 5550199</p>"
            f"<p>Email: <a href='mailto:{PRIMARY_EMAIL}'>{PRIMARY_EMAIL}</a></p>"
            f"</body></html>"
        ).encode("utf-8"),
    }

    def _mock_opener_open(self, req, *args, **kwargs):
        url_str = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        parsed = urllib.parse.urlparse(url_str)
        if parsed.hostname not in {PRIMARY_DOMAIN, f"www.{PRIMARY_DOMAIN}"}:
            raise AssertionError(f"Unexpected external crawl request blocked in QA-01E: {url_str}")
        boundary_calls["crawl"] += 1
        norm_url = f"https://{PRIMARY_DOMAIN}{parsed.path or '/'}"
        body = synthetic_pages.get(norm_url)
        if body is None:
            body = synthetic_pages[f"https://{PRIMARY_DOMAIN}/"]
        return _FakeHttpResponse(body, url=norm_url, status=200)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _mock_opener_open)

    # --- Mock 3: Lowest external transport boundary for Gemini Research (httpx.Client.post) ---
    orig_sync_post = httpx.Client.post

    def _mock_gemini_sync_post(self, url, *args, **kwargs):
        url_str = str(url)
        if "generativelanguage.googleapis.com" in url_str:
            boundary_calls["gemini"] += 1
            body_json = kwargs.get("json") or {}
            # Verify real gateway payload was constructed with snapshot content
            serialized = json.dumps(body_json)
            assert PRIMARY_DOMAIN in serialized
            extracted = _build_synthetic_gemini_13_fields_payload()
            response_payload = {
                "id": "chatcmpl-qa01e-synthetic-01",
                "object": "chat.completion",
                "model": "gemini-3.5-flash-lite",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(extracted),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 420,
                    "completion_tokens": 280,
                    "total_tokens": 700,
                },
            }
            return httpx.Response(
                200,
                json=response_payload,
                request=httpx.Request("POST", url_str),
            )
        return orig_sync_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "post", _mock_gemini_sync_post)

    op_password = "Qa01eOperatorPass123!"

    # =========================================================================
    # STAGE 1: Real Operator Authentication & Unauthorized Mutation Rejection
    # =========================================================================
    with open_authenticated_test_client(
        primary_db,
        role="operator",
        password=op_password,
        login=False,
        provision_user=True,
        follow_redirects=False,
    ) as unauth_sess:
        unauth_resp = unauth_sess.client.post(
            "/sales/sources/manual-seed",
            data=unauth_sess.csrf_form({
                "company_name": "Unauthorized Seed Co",
                "domain": "unauth-seed.example",
            }),
            headers=unauth_sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert unauth_resp.status_code == 401

    draft_subject = "QA-01E BIM Collaboration Proposal — Nordic Alpha"
    draft_body = (
        "Gentile Ing. Elena Bianchi,\n"
        "We would be pleased to discuss BIM automation and Revit workflow collaboration.\n"
        "Cordiali saluti,\n"
        "pyBIM Team"
    )
    draft_id = ""
    snapshot_id = ""

    with open_authenticated_test_client(
        primary_db,
        role="operator",
        password=op_password,
        login=True,
        follow_redirects=False,
    ) as sess:
        svcs = get_console_services()
        cand_store = svcs["cand_store"]
        rev_store = svcs["rev_store"]
        reg_store = LeadRegisterStore(db_path=str(primary_db))
        snap_store = ResearchSnapshotStore(db_path=research_cache_db)

        assert cand_store.get_by_domain("unauth-seed.example") is None

        # =====================================================================
        # STAGE 2: Three Company Intake Paths + Deduplication + Exclusion + DNC
        # =====================================================================
        # 2A. Brave Discovery: Preview first (zero network calls), then confirmed live search
        prev_disc = sess.client.post(
            "/sales/discovery/run",
            data=sess.csrf_form({
                "query": "BIM coordination studio",
                "country": "Italy",
                "city": "Padova",
                "category": "BIM Engineering",
                "sources": "brave_job_search",
                "is_preview": "1",
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert prev_disc.status_code == 303
        assert boundary_calls["brave"] == 0
        prev_qs = urllib.parse.parse_qs(urllib.parse.urlparse(prev_disc.headers["location"]).query)
        preview_token = prev_qs["preview_token"][0]

        live_disc = sess.client.post(
            "/sales/discovery/run",
            data=sess.csrf_form({
                "query": "BIM coordination studio",
                "country": "Italy",
                "city": "Padova",
                "category": "BIM Engineering",
                "sources": "brave_job_search",
                "confirm_live": "1",
                "billing_confirmed": "true",
                "idempotency_token": preview_token,
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert live_disc.status_code == 303
        assert "error=" not in live_disc.headers.get("location", "")
        assert boundary_calls["brave"] == 1
        assert cand_store.get_by_id(PRIMARY_CID) is not None
        assert cand_store.get_by_id(EXCLUDED_CID) is not None

        # 2B. Manual Company Entry (distinct eligible + overlapping duplicate check)
        manual_new = sess.client.post(
            "/sales/sources/manual-seed",
            data=sess.csrf_form({
                "company_name": "Beta Manual Studio",
                "domain": MANUAL_CTRL_DOMAIN,
                "country": "Italy",
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert manual_new.status_code == 303
        assert cand_store.get_by_id(MANUAL_CTRL_CID) is not None

        manual_overlap = sess.client.post(
            "/sales/sources/manual-seed",
            data=sess.csrf_form({
                "company_name": "Nordic BIM Alpha Duplicate Attempt",
                "domain": PRIMARY_DOMAIN,
                "country": "Italy",
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert manual_overlap.status_code == 303
        assert "already exists" in urllib.parse.unquote(manual_overlap.headers.get("location", "")).lower()

        # 2C. Synthetic Excel Preview (zero premature persistence) -> Confirm
        wb_path = _build_synthetic_excel_workbook(tmp_path / "qa01e_intake.xlsx")
        xl_prev = sess.client.post(
            "/sales/sources/import-history/preview",
            data=sess.csrf_form({"file_path": str(wb_path)}),
            headers=sess.csrf_headers({"Origin": "http://testserver", "Accept": "application/json"}),
        )
        assert xl_prev.status_code == 200
        xl_pdata = xl_prev.json()
        assert xl_pdata["readiness_status"] == "READY"
        assert xl_pdata["is_lead_research"] is True
        assert cand_store.get_by_id(EXCEL_ELIGIBLE_CID) is None

        xl_conf = sess.client.post(
            "/sales/sources/import-history/confirm",
            data=sess.csrf_form({
                "file_path": str(wb_path),
                "file_hash": xl_pdata["file_hash"],
                "preview_token": xl_pdata["preview_token"],
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert xl_conf.status_code in (200, 303)
        assert cand_store.get_by_id(EXCEL_ELIGIBLE_CID) is not None
        dnc_ctrl = cand_store.get_by_id(EXCEL_DNC_CID)
        assert dnc_ctrl is not None
        assert dnc_ctrl.cold_outreach_allowed is False

        # Verify deduplication: exactly 1 candidate row for PRIMARY_DOMAIN across all 3 intake paths
        with sqlite3.connect(str(primary_db)) as conn:
            primary_rows = conn.execute(
                "SELECT COUNT(*) FROM candidate_companies WHERE company_domain = ?",
                (PRIMARY_DOMAIN,),
            ).fetchone()[0]
            assert primary_rows == 1

        # 2D. Exclusion Registry control: exclude EXCLUDED_CID and confirm crawl is blocked
        excl_resp = sess.client.post(
            f"/sales/candidates/{EXCLUDED_CID}/exclude",
            data=sess.csrf_form({"reason": "NOT_A_FIT_SERVICES", "notes": "QA-01E control exclusion"}),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert excl_resp.status_code == 303
        blocked_crawl = sess.client.post(
            f"/sales/candidates/{EXCLUDED_CID}/research",
            data=sess.csrf_form({}),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert blocked_crawl.status_code == 303
        assert "excluded" in urllib.parse.unquote(blocked_crawl.headers.get("location", "")).lower()
        assert boundary_calls["crawl"] == 0

        # =====================================================================
        # STAGE 3: Bounded Website Crawl & ResearchSnapshotStore Persistence
        # =====================================================================
        crawl_resp = sess.client.post(
            f"/sales/candidates/{PRIMARY_CID}/research",
            data=sess.csrf_form({}),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert crawl_resp.status_code == 303
        assert "error=" not in crawl_resp.headers.get("location", "")
        assert boundary_calls["crawl"] >= 1
        crawl_calls_after_stage3 = boundary_calls["crawl"]

        latest_snap = snap_store.get_latest_snapshot(PRIMARY_CID)
        assert latest_snap is not None
        assert latest_snap.candidate_id == PRIMARY_CID
        assert latest_snap.canonical_domain == PRIMARY_DOMAIN
        assert latest_snap.pages_succeeded >= 1
        snapshot_id = latest_snap.snapshot_id

        # =====================================================================
        # STAGE 4: Existing Gemini Research via Server-Minted Analysis Auth Token
        # =====================================================================
        research_page = sess.client.get(f"/sales/candidates/{PRIMARY_CID}/research")
        assert research_page.status_code == 200
        tok_match = re.search(r'name="auth_token"\s+value="([^"]+)"', research_page.text)
        assert tok_match is not None, "Expected server-minted analysis auth_token in research review page"
        analysis_auth_token = tok_match.group(1)

        analyze_resp = sess.client.post(
            f"/sales/candidates/{PRIMARY_CID}/analyze",
            data=sess.csrf_form({
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "snapshot_id": snapshot_id,
                "auth_token": analysis_auth_token,
                "operator_confirmed": "1",
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert analyze_resp.status_code == 303
        assert "error=" not in analyze_resp.headers.get("location", ""), analyze_resp.headers.get("location")
        assert boundary_calls["gemini"] == 1

        latest_analysis = snap_store.get_latest_analysis(PRIMARY_CID, snapshot_id=snapshot_id)
        assert latest_analysis is not None
        assert latest_analysis.status == "SUCCESS"
        assert latest_analysis.provider == "gemini"
        assert latest_analysis.proposed_fields.get("contact_email_addresses", {}).get("value") == PRIMARY_EMAIL

        # =====================================================================
        # STAGE 5: Actual 13-Field Evidence Review & Finalization into Lead Register
        # =====================================================================
        save_research_resp = sess.client.post(
            f"/sales/candidates/{PRIMARY_CID}/research/save",
            data=sess.csrf_form({
                "company_name": "Nordic BIM Alpha Studio",
                "priority_level": "A",
                "priority_rationale": "Strong BIM coordination and Revit automation fit in target European market.",
                "legal_identity": "Nordic BIM Alpha Studio S.r.l.",
                "geographic_location": "Via Roma 12, Padova, Italy",
                "telephone_numbers": "+39 049 5550199",
                "contact_email_addresses": PRIMARY_EMAIL,
                "responsible_person": "Ing. Elena Bianchi",
                "business_activities": "Architectural BIM coordination, Revit automation, and digital twin consulting",
                "official_website": f"https://{PRIMARY_DOMAIN}/",
                "descriptions_and_notes": "Mid-size European BIM architecture studio active in Revit and IFC workflows.",
                "job_advertisement_links": "Not Found",
                "other_links_and_references": f"https://{PRIMARY_DOMAIN}/contatti",
                "apply_company_name": "1",
                "apply_priority": "1",
                "apply_legal_identity": "1",
                "apply_geographic_location": "1",
                "apply_telephone_numbers": "1",
                "apply_contact_email_addresses": "1",
                "apply_responsible_person": "1",
                "apply_business_activities": "1",
                "apply_official_website": "1",
                "apply_descriptions_and_notes": "1",
                "apply_other_links_and_references": "1",
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert save_research_resp.status_code == 303
        assert "error=" not in save_research_resp.headers.get("location", ""), save_research_resp.headers.get("location")

        finalize_resp = sess.client.post(
            f"/sales/candidates/{PRIMARY_CID}/research/finalize",
            data=sess.csrf_form({}),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert finalize_resp.status_code == 303
        assert "error=" not in finalize_resp.headers.get("location", ""), finalize_resp.headers.get("location")

        lead_rec = reg_store.get_record(PRIMARY_CID)
        assert lead_rec is not None
        assert lead_rec.verification_status == "OPERATOR_REVIEWED"
        assert lead_rec.contact_email_addresses == PRIMARY_EMAIL
        assert lead_rec.responsible_person == "Ing. Elena Bianchi"

        # Reopening Research view must trigger ZERO additional Crawl or Gemini calls
        reopen_research = sess.client.get(f"/sales/candidates/{PRIMARY_CID}/research")
        assert reopen_research.status_code == 200
        assert boundary_calls["crawl"] == crawl_calls_after_stage3
        assert boundary_calls["gemini"] == 1

        # =====================================================================
        # STAGE 6: Qualified Lead Transition & Suitability Approval
        # =====================================================================
        primary_cand = cand_store.get_by_id(PRIMARY_CID)
        assert primary_cand is not None
        assert is_candidate_qualified_lead(primary_cand)

        leads_page = sess.client.get("/sales/leads")
        assert leads_page.status_code == 200
        assert "Nordic BIM Alpha Studio" in leads_page.text

        approve_suitability = sess.client.post(
            f"/sales/candidates/{PRIMARY_CID}/review",
            data=sess.csrf_form({
                "decision": "approve",
                "notes": "Verified BIM fit and grounded contact email",
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert approve_suitability.status_code == 303

        primary_cand = cand_store.get_by_id(PRIMARY_CID)
        readiness_ok = evaluate_candidate_readiness(
            primary_cand,
            cand_store=cand_store,
            suppression_svc=svcs["suppression_svc"],
            reg_store=reg_store,
            rev_store=rev_store,
        )
        assert readiness_ok["effective_readiness"] == "draft_ready"

        # Verify excluded and DNC controls remain restricted
        excl_readiness = evaluate_candidate_readiness(
            cand_store.get_by_id(EXCLUDED_CID),
            cand_store=cand_store,
            suppression_svc=svcs["suppression_svc"],
            reg_store=reg_store,
            rev_store=rev_store,
        )
        assert excl_readiness["effective_readiness"] != "draft_ready"
        dnc_readiness = evaluate_candidate_readiness(
            cand_store.get_by_id(EXCEL_DNC_CID),
            cand_store=cand_store,
            suppression_svc=svcs["suppression_svc"],
            reg_store=reg_store,
            rev_store=rev_store,
        )
        assert dnc_readiness["is_previously_contacted"] is True

        # =====================================================================
        # STAGE 7: Candidate/ReviewStore Manual Draft & Approval (No Auto-Send)
        # =====================================================================
        create_draft_resp = sess.client.post(
            f"/sales/candidates/{PRIMARY_CID}/create-manual-draft",
            data=sess.csrf_form({
                "recipient_email": PRIMARY_EMAIL,
                "recipient_name": "Ing. Elena Bianchi",
                "sender_name": "pyBIM Team",
                "sender_email": "info@pybim.com",
                "subject": draft_subject,
                "body": draft_body,
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert create_draft_resp.status_code == 303
        draft_loc = create_draft_resp.headers.get("location", "")
        assert "error=" not in draft_loc, draft_loc
        assert "/sales/drafts/" in draft_loc
        draft_id = draft_loc.split("/sales/drafts/")[1].split("?")[0]

        stored_draft = rev_store.get_draft(draft_id)
        assert stored_draft is not None
        assert stored_draft.recipient_email == PRIMARY_EMAIL
        assert stored_draft.sender_email == "info@pybim.com"
        assert stored_draft.subject == draft_subject
        assert stored_draft.body == draft_body
        assert stored_draft.send_status != "sent"
        assert boundary_calls["gemini"] == 1  # zero LLM needed for manual drafting

        # Approve manual draft; must not fabricate sent history or outbound queue jobs
        approve_draft_resp = sess.client.post(
            f"/sales/drafts/{draft_id}/approve",
            data=sess.csrf_form({
                "revision": str(stored_draft.revision),
                "reviewer": sess.user.username,
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert approve_draft_resp.status_code == 303
        assert OutboundQueueStore(db_path=str(primary_db), auto_apply_schema=False).list_jobs(status="all") == []
        assert rev_store.get_draft(draft_id).send_status != "sent"

        # =====================================================================
        # STAGE 8: Real Isolated Chromium Browser Verification of Copy Controls
        # =====================================================================
        with run_loopback_asgi_server(sess.app) as base_url:
            with sync_playwright() as p:
                with open_isolated_chromium_context(
                    p,
                    allowed_origins=[base_url],
                    headless=True,
                ) as bs:
                    assert bs.browser_version.startswith("159.")
                    page = bs.context.new_page()

                    # Instrument ONLY navigator.clipboard.writeText into an in-page sink
                    # (never touches the host Windows clipboard; exercises real sales.js copyToClipboard)
                    page.add_init_script(
                        """
                        window.__qaClipboardSink = [];
                        Object.defineProperty(navigator, 'clipboard', {
                            configurable: true,
                            value: {
                                writeText: (text) => {
                                    window.__qaClipboardSink.push(String(text));
                                    return Promise.resolve();
                                }
                            }
                        });
                        """
                    )

                    # Authenticate via real /sales/login form (no forged cookies)
                    page.goto(f"{base_url}/sales/login", wait_until="networkidle")
                    page.fill('input[name="username"]', sess.user.username)
                    page.fill('input[name="password"]', op_password)
                    with page.expect_navigation(wait_until="networkidle"):
                        page.click('button[type="submit"]')
                    assert "/login" not in page.url

                    # Verify external network probe is blocked by isolated browser context
                    ext_blocked = page.evaluate(
                        """async () => {
                            try {
                                await fetch('https://blocked-qa01e.example.invalid/ping');
                                return false;
                            } catch (e) {
                                return true;
                            }
                        }"""
                    )
                    assert ext_blocked is True
                    assert any("blocked-qa01e.example.invalid" in u for u in bs.blocked_urls)

                    # Navigate to Candidate/ReviewStore draft detail page and click real copy controls
                    page.goto(f"{base_url}/sales/drafts/{draft_id}", wait_until="networkidle")
                    page.click("button:has-text('Copy Subject')")
                    page.wait_for_timeout(150)
                    page.click("button:has-text('Copy Email Body')")
                    page.wait_for_timeout(150)

                    copied = page.evaluate("() => window.__qaClipboardSink")
                    assert len(copied) == 2
                    assert copied[0].strip() == draft_subject
                    assert copied[1].strip() == draft_body

        # Copying must NEVER automatically mark the draft as sent
        assert rev_store.get_draft(draft_id).send_status != "sent"

        # =====================================================================
        # STAGE 9: Synthetic Operator-Confirmed External Send & Idempotency
        # =====================================================================
        manual_send_payload = sess.csrf_form({
            "channel": "email",
            "external_ref": "regit-manual-qa01e-001",
            "operator_notes": "Sent manually via Register.it Webmail after copy handoff",
            "confirm_external_transmission": "1",
        })
        send_log_resp = sess.client.post(
            f"/sales/drafts/{draft_id}/log-manual-send",
            data=manual_send_payload,
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert send_log_resp.status_code == 303
        assert "error=" not in send_log_resp.headers.get("location", ""), send_log_resp.headers.get("location")

        # Repeat exact confirmation -> idempotent, zero duplicate log rows
        send_log_repeat = sess.client.post(
            f"/sales/drafts/{draft_id}/log-manual-send",
            data=manual_send_payload,
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert send_log_repeat.status_code == 303

        with sqlite3.connect(str(primary_db)) as conn:
            log_count = conn.execute(
                "SELECT COUNT(*) FROM manual_outreach_log WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()[0]
            assert log_count == 1

        sent_draft = rev_store.get_draft(draft_id)
        assert sent_draft.send_status == "sent"
        assert sent_draft.subject == draft_subject
        assert sent_draft.body == draft_body

        contacted_cand = cand_store.get_by_id(PRIMARY_CID)
        assert contacted_cand.cold_outreach_allowed is False
        assert contacted_cand.previous_outreach_detected is True
        assert contacted_cand.historical_contact_status == "contacted"

        # =====================================================================
        # STAGE 10: Duplicate Cold-Outreach Prevention & Unrelated Control Eligibility
        # =====================================================================
        post_send_readiness = evaluate_candidate_readiness(
            contacted_cand,
            cand_store=cand_store,
            suppression_svc=svcs["suppression_svc"],
            reg_store=reg_store,
            rev_store=rev_store,
        )
        assert post_send_readiness["is_previously_contacted"] is True

        dup_draft_resp = sess.client.post(
            f"/sales/candidates/{PRIMARY_CID}/create-manual-draft",
            data=sess.csrf_form({
                "recipient_email": PRIMARY_EMAIL,
                "recipient_name": "Ing. Elena Bianchi",
                "sender_name": "pyBIM Team",
                "sender_email": "info@pybim.com",
                "subject": "Unauthorized Second Cold Draft",
                "body": "This cold draft must be blocked.",
            }),
            headers=sess.csrf_headers({"Origin": "http://testserver"}),
        )
        assert dup_draft_resp.status_code == 303
        assert "prior outreach" in urllib.parse.unquote(dup_draft_resp.headers.get("location", "")).lower()

        # Verify no second draft created and unrelated control remains eligible
        all_drafts, _ = rev_store.list_drafts()
        matching_drafts = [d for d in all_drafts if d.recipient_email == PRIMARY_EMAIL]
        assert len(matching_drafts) == 1
        assert cand_store.get_by_id(MANUAL_CTRL_CID).cold_outreach_allowed is True
        excel_ctrl = cand_store.get_by_id(EXCEL_ELIGIBLE_CID)
        # Strict Lead Research Import contract: unreviewed research imports remain uncontacted/unsuppressed
        # AND stay ineligible for cold outreach (cold_outreach_allowed=False, not draft_ready) until reviewed.
        assert excel_ctrl.cold_outreach_allowed is False
        assert excel_ctrl.historical_contact_status == "uncontacted"
        assert excel_ctrl.previous_outreach_detected is False
        assert excel_ctrl.suppressed is False
        excel_ctrl_readiness = evaluate_candidate_readiness(
            excel_ctrl,
            cand_store=cand_store,
            suppression_svc=svcs["suppression_svc"],
            reg_store=reg_store,
            rev_store=rev_store,
        )
        assert excel_ctrl_readiness["is_previously_contacted"] is False
        assert excel_ctrl_readiness["effective_readiness"] != "draft_ready"

    # =========================================================================
    # STAGE 11: Fresh Subprocess Restart & Persisted-State Verification
    # =========================================================================
    restart_check_script = (
        "import os, sqlite3\n"
        "from pathlib import Path\n"
        "from starlette.testclient import TestClient\n"
        "from backend.main import create_app\n"
        "from backend.sales_ui.router import evaluate_candidate_readiness, get_console_services\n"
        "from sales_engine.candidates.candidate_store import CandidateStore\n"
        "from sales_engine.leads.register_store import LeadRegisterStore\n"
        "from sales_engine.research.research_store import ResearchSnapshotStore\n"
        "from sales_engine.sending.review_store import ReviewStore\n"
        "from sales_engine.sending.outbound_queue_store import OutboundQueueStore\n"
        f"db = {str(primary_db)!r}\n"
        f"rc_db = {str(research_cache_db)!r}\n"
        f"cid = {PRIMARY_CID!r}\n"
        f"did = {draft_id!r}\n"
        f"sid = {snapshot_id!r}\n"
        "fresh_app = create_app()\n"
        "with TestClient(fresh_app) as client:\n"
        "    assert client.get('/sales/login').status_code == 200\n"
        "    svcs = get_console_services()\n"
        "    cand = CandidateStore(db).get_by_id(cid)\n"
        "    assert cand is not None and cand.cold_outreach_allowed is False\n"
        "    assert cand.previous_outreach_detected is True and cand.historical_contact_status == 'contacted'\n"
        "    readiness = evaluate_candidate_readiness(cand, cand_store=svcs['cand_store'], suppression_svc=svcs['suppression_svc'], reg_store=LeadRegisterStore(db), rev_store=svcs['rev_store'])\n"
        "    assert readiness['is_previously_contacted'] is True and readiness['can_generate_draft'] is False\n"
        "snap_store = ResearchSnapshotStore(rc_db)\n"
        "snap = snap_store.get_snapshot_by_id(sid)\n"
        "assert snap is not None and snap.pages_succeeded >= 1\n"
        "an = snap_store.get_latest_analysis(cid, snapshot_id=sid)\n"
        "assert an is not None and an.status == 'SUCCESS'\n"
        "lr = LeadRegisterStore(db).get_record(cid)\n"
        "assert lr is not None and lr.verification_status == 'OPERATOR_REVIEWED'\n"
        "dr = ReviewStore(db).get_draft(did)\n"
        f"assert dr is not None and dr.send_status == 'sent' and dr.subject == {draft_subject!r}\n"
        "assert OutboundQueueStore(db_path=db, auto_apply_schema=False).list_jobs(status='all') == []\n"
        "with sqlite3.connect(db) as conn:\n"
        "    assert conn.execute('SELECT COUNT(*) FROM manual_outreach_log WHERE draft_id = ?', (did,)).fetchone()[0] == 1\n"
        "print('QA01E_RESTART_PERSISTENCE_OK')\n"
    )
    proc = run_isolated_subprocess(
        [sys.executable, "-c", restart_check_script],
        isolated_db_path=primary_db,
        trusted_dir=tmp_path,
        extra_env={
            "SALESAI_RESEARCH_CACHE_DB": str(research_cache_db),
            "OUTBOUND_SEND_ENABLED": "false",
            "EMAIL_SEND_ENABLED": "false",
            "PILOT_ALLOW_LIVE_SEND": "false",
        },
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "QA01E_RESTART_PERSISTENCE_OK" in proc.stdout
