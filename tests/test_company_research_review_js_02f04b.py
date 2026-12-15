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
