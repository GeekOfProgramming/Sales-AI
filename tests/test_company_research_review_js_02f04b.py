"""
tests/test_company_research_review_js_02f04b.py
PHASE-02F-04B: Regression test for null-safe rrRefreshPreview() DOM guards when snapshot is absent.
"""

from __future__ import annotations

from pathlib import Path

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.models import CandidateCompany
from tests.support.authenticated_client import open_authenticated_test_client


def test_research_review_without_snapshot_guards_rr_refresh_preview_dom(tmp_path: Path):
    db_file = tmp_path / "rr_js_guard.db"
    cid = "cand:domain:no-snap-js.it"
    with open_authenticated_test_client(db_file, role="operator") as sess:
        cand_store = CandidateStore(db_path=str(db_file))
        cand_store.save_candidate(
            CandidateCompany(
                candidate_id=cid,
                company_name="No Snapshot JS Guard Srl",
                company_domain="no-snap-js.it",
                country="Italy",
            )
        )
        resp = sess.client.get(f"/sales/candidates/{cid}/research")
        assert resp.status_code == 200
        html = resp.text
        # Without snapshot, formAnalyzeLLM / rrInputProvider is omitted
        assert 'id="rrInputProvider"' not in html
        # rrRefreshPreview must guard against null elements before setting .value
        assert "if (inP) inP.value = pid;" in html
        assert "if (inM) inM.value = mid;" in html
        assert "if (inT) inT.value = tr;" in html
        assert "if (inMode) inMode.value = rm;" in html
        assert "if (authEl) authEl.value = data.auth_token;" in html
        assert "document.getElementById('rrInputProvider').value =" not in html
        # OP-03: aligned ProviderTransport enum options
        assert 'value="openai_compatible"' in html
        assert 'value="gemini_native"' in html
        assert 'value="cohere_v2"' in html
        assert 'value="google_gemini_native"' not in html
        # OP-05: clarified advisory vs admission labels
        assert "Advisory Full-Snapshot Est.:" in html
        assert "Chunk-1 Preflight (Controls Admission):" in html


def test_research_review_op03_transport_and_op04_progress_with_snapshot(tmp_path: Path, monkeypatch):
    from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore
    db_file = tmp_path / "rr_op03_04.db"
    res_db = tmp_path / "research_cache.sqlite3"
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(res_db))
    cid = "cand:domain:tecno-op04.it"
    with open_authenticated_test_client(db_file, role="operator") as sess:
        cand_store = CandidateStore(db_path=str(db_file))
        cand_store.save_candidate(
            CandidateCompany(
                candidate_id=cid,
                company_name="Tecno OP04 Srl",
                company_domain="tecno-op04.it",
                country="Italy",
            )
        )
        snap_store = ResearchSnapshotStore(db_path=str(res_db))
        snap_id = "snap_op04_1"
        snap_store.create_snapshot(
            snapshot_id=snap_id,
            candidate_id=cid,
            canonical_domain="tecno-op04.it",
            company_name="Tecno OP04 Srl",
            research_status="complete",
            pages=[
                PageEvidence(
                    snapshot_id=snap_id,
                    evidence_id=f"ev_{i}",
                    requested_url=f"https://tecno-op04.it/p{i}",
                    resolved_url=f"https://tecno-op04.it/p{i}",
                    page_type="SERVICES",
                    http_status=200,
                    retrieval_status="FETCH_SUCCESS",
                    retrieved_at="2026-12-15T10:00:00Z",
                    title=f"Services {i}",
                    meta_description="BIM",
                    content_sha256=f"sha_{i}",
                    cleaned_text="Revit BIM engineering services for buildings and infrastructure.",
                    extraction_quality_status="RICH_CONTENT",
                )
                for i in range(1, 5)
            ],
        )

        # OP-04: With 4 selected pages and 0 analyzed chunks, UI must show Analyzed: 0/40 (NOT 4/40)
        resp = sess.client.get(f"/sales/candidates/{cid}/research")
        assert resp.status_code == 200
        assert "Successfully Analyzed: 0/40" in resp.text

        # OP-03: Valid openai_compatible transport succeeds; unsupported cohere_v2 for gemini returns 400
        r_ok = sess.client.get(
            f"/sales/candidates/{cid}/research/preview-estimate?provider=gemini&model=gemini-3.5-flash-lite&transport=openai_compatible&snapshot_id={snap_id}"
        )
        assert r_ok.status_code == 200 and r_ok.json()["ok"] is True
        r_bad = sess.client.get(
            f"/sales/candidates/{cid}/research/preview-estimate?provider=gemini&model=gemini-3.5-flash-lite&transport=cohere_v2&snapshot_id={snap_id}"
        )
        assert r_bad.status_code == 400 and r_bad.json()["ok"] is False
        r_legacy_bad = sess.client.get(
            f"/sales/candidates/{cid}/research/preview-estimate?provider=gemini&model=gemini-3.5-flash-lite&transport=google_gemini_native&snapshot_id={snap_id}"
        )
        assert r_legacy_bad.status_code == 400 and r_legacy_bad.json()["ok"] is False
