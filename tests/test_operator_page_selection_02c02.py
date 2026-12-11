"""
tests/test_operator_page_selection_02c02.py
PHASE-02C-02: Focused QA for selector quality acceptance (coverage inflation fix,
unique project/client near-duplicate preservation), versioned operator page
selection persistence, override safety, stale fingerprint rejection, actual
execution parity, and authenticated functional UI QA (FastAPI TestClient —
distinct from real browser QA).
Zero live HTTP, zero live AI/Brave calls, zero budget reservations on edit.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany
from sales_engine.research.company_analysis_service import (
    estimate_analysis_preflight,
    execute_company_analysis,
    select_pages_for_analysis,
)
from sales_engine.research.content_extraction import ExtractionQualityStatus
from sales_engine.research.intelligent_page_selector import (
    SelectionOverrideContract,
    run_intelligent_page_selection,
    validate_operator_selection_request,
)
from sales_engine.research.research_store import (
    AnalysisChunkRecord,
    PageEvidence,
    ResearchSnapshot,
    ResearchSnapshotStore,
)


def _make_page(
    ev_id: str,
    url: str,
    title: str,
    body: str,
    page_type: str = "SERVICES",
    quality: str = ExtractionQualityStatus.CONTENT_VALID.value,
) -> PageEvidence:
    now = datetime.now(timezone.utc).isoformat()
    c_hash = hashlib.sha256(body.lower().encode("utf-8")).hexdigest() if body else "0" * 64
    return PageEvidence(
        snapshot_id="",
        evidence_id=ev_id,
        requested_url=url,
        resolved_url=url,
        page_type=page_type,
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at=now,
        title=title,
        meta_description=None,
        content_sha256=c_hash,
        cleaned_text=body,
        extraction_quality_status=quality,
        extraction_quality_json={"quality_status": quality, "is_ai_eligible": quality == ExtractionQualityStatus.CONTENT_VALID.value},
        body_content_sha256=c_hash if quality == ExtractionQualityStatus.CONTENT_VALID.value else None,
    )


# ---------------------------------------------------------------------------
# 1. Mission 2 Acceptance: Coverage Inflation Fix & Unique Project Retention
# ---------------------------------------------------------------------------

def test_coverage_inflation_fixed_and_distinct_projects_preserved_across_similar_templates():
    # A generic short page with NO legal form, NO contact, NO projects must NOT inflate coverage!
    p_thin = _make_page(
        "EV_01",
        "https://thin.example/info",
        "Thin Engineering",
        "We deliver general advisory work across the region.",
        page_type="OTHER",
    )
    snap_thin = ResearchSnapshot(
        snapshot_id="snap_thin",
        candidate_id="cand:domain:thin.example",
        canonical_domain="thin.example",
        company_name="Thin",
        created_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:00Z",
        crawler_version="2.1.0",
        parser_version="2.1.0",
        dataset_schema_version="1.0.0",
        research_status="complete",
        pages_attempted=1,
        pages_succeeded=1,
        content_checksum="chk_thin",
        pages=[p_thin],
    )
    _, _, meta_thin = run_intelligent_page_selection(snap_thin)
    # company_name & official_website are URL_TITLE_POTENTIAL, NOT body-supported coverage!
    assert meta_thin["field_coverage_matrix"]["official_website"]["status"] == "URL_TITLE_POTENTIAL"
    assert meta_thin["field_coverage_matrix"]["company_name"]["status"] == "URL_TITLE_POTENTIAL"
    assert meta_thin["covered_fields_count"] == 0
    assert meta_thin["url_title_only_fields_count"] == 2

    # Two template-similar project pages with distinct project names MUST BOTH be retained!
    tpl = (
        "Complete multidisciplinary BIM structural and MEP engineering design, Revit coordination, "
        "clash detection, and executive construction documentation delivered on schedule for "
    )
    p_proj1 = _make_page("EV_01", "https://proj.example/projects/san-raffaele", "Project 1", f"{tpl} Ospedale San Raffaele.", page_type="PROJECTS")
    p_proj2 = _make_page("EV_02", "https://proj.example/projects/sant-orsola", "Project 2", f"{tpl} Ospedale Sant'Orsola.", page_type="PROJECTS")
    snap_proj = ResearchSnapshot(
        snapshot_id="snap_proj",
        candidate_id="cand:domain:proj.example",
        canonical_domain="proj.example",
        company_name="Proj Eng",
        created_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:00Z",
        crawler_version="2.1.0",
        parser_version="2.1.0",
        dataset_schema_version="1.0.0",
        research_status="complete",
        pages_attempted=2,
        pages_succeeded=2,
        content_checksum="chk_proj",
        pages=[p_proj1, p_proj2],
    )
    sel_proj, _, _ = run_intelligent_page_selection(snap_proj)
    assert len(sel_proj) == 2


# ---------------------------------------------------------------------------
# 2. Override Safety, Selection Versioning, Stale Fingerprints & Execution Parity
# ---------------------------------------------------------------------------

def test_override_safety_versioning_stale_fingerprint_and_actual_execution_wiring(tmp_path: Path):
    db_path = tmp_path / "sel02c02.sqlite3"
    store = ResearchSnapshotStore(db_path=db_path)
    cid = "cand:domain:sel-test.it"

    p1 = _make_page("EV_01", "https://sel-test.it/services", "Services", "Sel Test S.r.l. delivers BIM Revit MEP and structural engineering services across Italy.", page_type="SERVICES")
    p2 = _make_page("EV_02", "https://sel-test.it/contact", "Contact", "Contact info@sel-test.it, +39 02 33445566, Via Torino 12, P.IVA 01234567890.", page_type="CONTACT")
    p3_bad = _make_page("EV_03", "https://sel-test.it/title-only", "Title Only", "", page_type="SERVICES", quality=ExtractionQualityStatus.TITLE_ONLY.value)
    snap = store.create_snapshot(
        candidate_id=cid,
        canonical_domain="sel-test.it",
        company_name="Sel Test S.r.l.",
        pages=[p1, p2, p3_bad],
        research_status="complete",
    )

    # 1. Invalid evidence ID, external URL, and TITLE_ONLY page all rejected by override validator!
    ok_ext, errs_ext = validate_operator_selection_request(snap, ["https://evil.com/page"])
    assert ok_ext is False and any("external" in e.lower() for e in errs_ext)

    ok_bad, errs_bad = validate_operator_selection_request(snap, ["EV_01", "EV_03"])
    assert ok_bad is False and any("TITLE_ONLY" in e for e in errs_bad)

    ok_lim, errs_lim = validate_operator_selection_request(snap, ["EV_01", "EV_02"], max_total_pages=1)
    assert ok_lim is False and any("exceeds hard limit" in e.lower() for e in errs_lim)

    # 2. Save manual selection choosing ONLY EV_02 -> preview & cost recalculate & execution uses ONLY EV_02!
    ov = SelectionOverrideContract(selected_evidence_ids=["EV_02"], selection_mode="MANUAL_OVERRIDE", override_actor="owner")
    pf_manual = estimate_analysis_preflight(snap, overrides=ov)
    sm_manual = pf_manual["selection_metadata"]
    assert pf_manual["eligible_pages_count"] == 1
    assert sm_manual["selected_evidence_ids"] == ["EV_02"]

    store.save_page_selection(
        candidate_id=cid,
        snapshot_id=snap.snapshot_id,
        snapshot_checksum=snap.content_checksum,
        selection_mode="MANUAL_OVERRIDE",
        selected_evidence_ids=["EV_02"],
        excluded_evidence_ids=["EV_01", "EV_03"],
        content_fingerprints=sm_manual["content_fingerprints"],
        selection_policy_version=sm_manual["selection_policy_version"],
        selection_plan_fingerprint=sm_manual["selection_plan_fingerprint"],
        knowledge_provenance=sm_manual["knowledge_provenance"],
        operator_id="owner",
    )

    # 3. Tampered / stale fingerprint rejected fail-closed BEFORE any provider call or budget reservation!
    spy_gw = MagicMock()
    rec_stale = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        snapshot_store=store,
        gateway_override=spy_gw,
        require_auth=False,
        expected_selection_fingerprint="tampered_fingerprint_000",
    )
    assert rec_stale.status == "FAILED"
    assert "fingerprint mismatch" in (rec_stale.diagnostic_info or "").lower()
    assert spy_gw.generate.call_count == 0
    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM research_budget_cycles;").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM research_attempt_reservations;").fetchone()[0] == 0

    # 4. Clear selection (0 pages) -> blocks execution cleanly with 0 reservations & 0 provider calls
    store.save_page_selection(
        candidate_id=cid,
        snapshot_id=snap.snapshot_id,
        snapshot_checksum=snap.content_checksum,
        selection_mode="MANUAL_OVERRIDE",
        selected_evidence_ids=[],
        excluded_evidence_ids=["EV_01", "EV_02", "EV_03"],
        content_fingerprints={},
        selection_policy_version=sm_manual["selection_policy_version"],
        selection_plan_fingerprint="empty_fp",
        knowledge_provenance=sm_manual["knowledge_provenance"],
        operator_id="owner",
    )
    rec_empty = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        snapshot_store=store,
        gateway_override=spy_gw,
        require_auth=False,
    )
    assert rec_empty.status == "FAILED"
    assert spy_gw.generate.call_count == 0
    assert len(store.list_page_selections(cid, snap.snapshot_id)) == 2


# ---------------------------------------------------------------------------
# 3. Authenticated Functional UI QA (FastAPI TestClient, Not Real Browser)
# ---------------------------------------------------------------------------

def test_authenticated_functional_ui_selection_controls_and_csrf(tmp_path: Path, monkeypatch):
    """Authenticated FastAPI TestClient functional QA (explicitly labeled as TestClient, not live browser)."""
    from tests.support.authenticated_client import open_authenticated_test_client

    primary_db = tmp_path / "ui_primary.db"
    research_db = tmp_path / "ui_research.sqlite3"
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(research_db))

    with open_authenticated_test_client(primary_db, role="operator") as auth_sess:
        client = auth_sess.client
        cand_store = CandidateStore(db_path=str(primary_db))
        cid = "cand:domain:ui-sel.it"
        cand_store.save_candidate(
            CandidateCompany(
                candidate_id=cid,
                company_name="UI Selection S.r.l.",
                company_domain="ui-sel.it",
                country="Italy",
                source="synthetic_qa",
            )
        )
        snap_store = ResearchSnapshotStore(db_path=research_db)
        p1 = _make_page("EV_01", "https://ui-sel.it/services", "Services", "UI Selection S.r.l. delivers BIM Revit and structural engineering services.", page_type="SERVICES")
        p2 = _make_page("EV_02", "https://ui-sel.it/contact", "Contact", "Contact info@ui-sel.it, +39 02 1234567, Via Dante 1, P.IVA 09876543210.", page_type="CONTACT")
        p3 = _make_page("EV_03", "https://ui-sel.it/empty", "Empty", "", page_type="OTHER", quality=ExtractionQualityStatus.TITLE_ONLY.value)
        snap = snap_store.create_snapshot(
            candidate_id=cid,
            canonical_domain="ui-sel.it",
            company_name="UI Selection S.r.l.",
            pages=[p1, p2, p3],
            research_status="complete",
        )

        # 1. GET Research Review renders selection controls & zero DB mutations
        r_get = client.get(f"/sales/candidates/{cid}/research")
        assert r_get.status_code == 200
        assert "formOperatorPageSelection" in r_get.text
        assert "Restore Recommended" in r_get.text
        assert snap_store.get_active_page_selection(cid, snap.snapshot_id) is None

        m_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_get.text)
        assert m_csrf is not None
        csrf = m_csrf.group(1)

        # 2. Missing CSRF is rejected (403)
        r_nocsrf = client.post(
            f"/sales/candidates/{cid}/research/selection",
            data={"snapshot_id": snap.snapshot_id, "action": "save", "selected_evidence_ids": ["EV_02"]},
            follow_redirects=False,
        )
        assert r_nocsrf.status_code == 403

        # 3. Valid authenticated + CSRF manual selection saves EV_02 only & updates preview!
        r_save = client.post(
            f"/sales/candidates/{cid}/research/selection",
            data={"csrf_token": csrf, "snapshot_id": snap.snapshot_id, "action": "save", "selected_evidence_ids": ["EV_02"]},
            follow_redirects=False,
        )
        assert r_save.status_code == 303
        saved = snap_store.get_active_page_selection(cid, snap.snapshot_id)
        assert saved is not None and saved["selected_evidence_ids"] == ["EV_02"]
        assert saved["selection_mode"] == "MANUAL_OVERRIDE"

        # Zero budget reservations created by selection editing!
        with sqlite3.connect(str(research_db)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM research_budget_cycles;").fetchone()[0] == 0

        # 4. Attempting to include TITLE_ONLY EV_03 via POST is rejected!
        r_bad = client.post(
            f"/sales/candidates/{cid}/research/selection",
            data={"csrf_token": csrf, "snapshot_id": snap.snapshot_id, "action": "save", "selected_evidence_ids": ["EV_02", "EV_03"]},
            follow_redirects=False,
        )
        assert r_bad.status_code == 303
        assert "error=" in r_bad.headers["location"]

        # 5. Restore recommended selection works reversibly
        r_rest = client.post(
            f"/sales/candidates/{cid}/research/selection",
            data={"csrf_token": csrf, "snapshot_id": snap.snapshot_id, "action": "restore"},
            follow_redirects=False,
        )
        assert r_rest.status_code == 303
        restored = snap_store.get_active_page_selection(cid, snap.snapshot_id)
        assert restored is not None and restored["selection_mode"] == "RECOMMENDED_RESTORED"
