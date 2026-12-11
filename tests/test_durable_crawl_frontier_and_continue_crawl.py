"""
tests/test_durable_crawl_frontier_and_continue_crawl.py
PHASE-02B-02: Focused synthetic QA for durable crawl frontier persistence,
Continue Crawl reliability (including Tecnoengineering-style 18/19 + 404 + 28 frontier),
conservative transient/terminal error policy, concurrency safety, legacy compatibility,
and 02B-01 extraction quality retention.
Zero live HTTP, zero live Gemini/Brave calls.
"""

from __future__ import annotations

import hashlib
import sqlite3
import urllib.error
import urllib.robotparser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

from sales_engine.research.company_research_service import PageFetchResult
from sales_engine.research.content_extraction import (
    ExtractionQualityStatus,
    extract_html_content_with_quality,
)
from sales_engine.research.crawl_frontier import (
    CrawlFrontierEntry,
    FrontierState,
    RetrievalErrorClass,
    acquire_crawl_lock,
    classify_retrieval_failure,
    release_crawl_lock,
)
from sales_engine.research.research_store import (
    AnalysisChunkRecord,
    PageEvidence,
    ResearchSnapshotStore,
)
from sales_engine.research.website_crawler import CrawlBudget, WebsiteCrawlerV2


def _make_valid_fetch(url: str, body_text: str, links: Optional[List[Dict[str, str]]] = None) -> PageFetchResult:
    html = f"<html><head><title>Page {url}</title></head><body><main><p>{body_text}</p></main></body></html>"
    rep = extract_html_content_with_quality(html, url=url, http_status=200)
    res = PageFetchResult(url=url, page_type="SERVICES", status="FETCH_SUCCESS")
    res.http_status = 200
    res.raw_html = html
    res.title = rep.title
    res.meta_description = rep.meta_description
    res.text_content = rep.extracted_body_text
    res.links = list(links or [])
    res.extraction_quality_status = rep.quality_status.value
    res.extraction_quality_json = rep.to_metadata_dict()
    res.body_content_sha256 = rep.body_content_sha256
    res.raw_response_sha256 = rep.raw_response_sha256
    return res


def _make_title_only_fetch(url: str, title: str = "Title Only Page") -> PageFetchResult:
    html = f"<html><head><title>{title}</title></head><body></body></html>"
    rep = extract_html_content_with_quality(html, url=url, http_status=200)
    res = PageFetchResult(url=url, page_type="SERVICES", status="FETCH_SUCCESS")
    res.http_status = 200
    res.raw_html = html
    res.title = rep.title
    res.text_content = rep.extracted_body_text
    res.extraction_quality_status = rep.quality_status.value
    res.extraction_quality_json = rep.to_metadata_dict()
    res.body_content_sha256 = rep.body_content_sha256
    res.raw_response_sha256 = rep.raw_response_sha256
    return res


def _make_http_error_fetch(url: str, code: int, retry_after: Optional[str] = None) -> PageFetchResult:
    res = PageFetchResult(url=url, page_type="SERVICES", status="FETCH_FAILED")
    res.http_status = code
    res.error_message = f"HTTP {code}"
    res.response_headers = {"Retry-After": retry_after} if retry_after else {}
    return res


def _seed_tecnoengineering_style_legacy_snapshot(store: ResearchSnapshotStore) -> str:
    """
    Synthetic Tecnoengineering-style legacy snapshot:
    - 19 page_evidences (EV_01..EV_19): 18 FETCH_SUCCESS + 1 HTTP 404 at EV_12 (/bim-revit/BIMObject)
    - Outgoing links expose 28 remaining in-scope frontier URLs
    - Zero pre-existing crawl_frontier_entries rows (legacy snapshot)
    """
    now = datetime.now(timezone.utc).isoformat()
    pages: List[PageEvidence] = []
    remaining_links = [{"href": f"/service-item-{i}", "text": f"Service {i}"} for i in range(1, 29)]
    for i in range(1, 20):
        ev_id = f"EV_{i:02d}"
        if i == 12:
            pages.append(
                PageEvidence(
                    snapshot_id="",
                    evidence_id=ev_id,
                    requested_url="https://synth-tecno.com/bim-revit/BIMObject",
                    resolved_url="https://synth-tecno.com/bim-revit/BIMObject",
                    page_type="BIM_CAPABILITIES",
                    http_status=404,
                    retrieval_status="FETCH_FAILED",
                    retrieved_at=now,
                    title=None,
                    meta_description=None,
                    content_sha256="0" * 64,
                    cleaned_text="",
                    error_message="HTTP Error 404: Not Found",
                )
            )
        else:
            url = "https://synth-tecno.com/" if i == 1 else f"https://synth-tecno.com/prior-{i}"
            body = f"Engineering BIM structural services and Revit coordination details for page {i}."
            pages.append(
                PageEvidence(
                    snapshot_id="",
                    evidence_id=ev_id,
                    requested_url=url,
                    resolved_url=url,
                    page_type="SERVICES",
                    http_status=200,
                    retrieval_status="FETCH_SUCCESS",
                    retrieved_at=now,
                    title=f"Prior Page {i}",
                    meta_description=None,
                    content_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
                    cleaned_text=body,
                    links=remaining_links if i == 1 else [],
                )
            )
    snap = store.create_snapshot(
        candidate_id="cand:domain:synth-tecno.com",
        canonical_domain="synth-tecno.com",
        company_name="Synth Tecnoengineering",
        pages=pages,
        research_status="partial",
    )
    return snap.snapshot_id


# ---------------------------------------------------------------------------
# 1. Tecnoengineering-Style Resume (+20), Fewer Than Limit (+8), & Exhausted
# ---------------------------------------------------------------------------

def test_tecnoengineering_style_resume_20_then_8_then_exhausted_no_ev_collision(tmp_path: Path):
    store = ResearchSnapshotStore(db_path=tmp_path / "tecno.sqlite3")
    parent_sid = _seed_tecnoengineering_style_legacy_snapshot(store)
    fetched_urls: List[str] = []

    def fake_fetch(url: str, page_type: str, authorized_domain: Optional[str] = None) -> PageFetchResult:
        fetched_urls.append(url)
        return _make_valid_fetch(url, f"Detailed BIM and MEP engineering content extracted from {url}.")

    crawler_20 = WebsiteCrawlerV2(snapshot_store=store, budget=CrawlBudget(max_pages=20))
    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler_20, "_fetch_robots_txt", return_value=(None, "Default allow")), \
         patch.object(crawler_20, "_discover_sitemap_urls", return_value=[]), \
         patch.object(crawler_20, "_fetch_page", side_effect=fake_fetch):
        res1 = crawler_20.crawl_website(
            candidate_id="cand:domain:synth-tecno.com",
            canonical_domain="synth-tecno.com",
            company_name="Synth Tecnoengineering",
            resume_snapshot_id=parent_sid,
        )

    assert res1.status == "partial"
    assert res1.continuation_status == "partial"
    assert res1.previous_pages_count == 18
    assert res1.newly_fetched_count == 20
    assert res1.pages_succeeded == 38
    assert res1.remaining_urls_count == 8
    assert res1.terminal_failures_count == 1
    assert res1.parent_snapshot_id == parent_sid
    assert res1.snapshot_id != parent_sid
    # Terminal 404 URL was NOT retried automatically
    assert "https://synth-tecno.com/bim-revit/BIMObject" not in fetched_urls
    # Child snapshot persisted with lineage & unique evidence_ids
    child1 = store.get_snapshot_by_id(res1.snapshot_id)
    assert child1 is not None and child1.parent_snapshot_id == parent_sid
    assert len({p.evidence_id for p in child1.pages}) == len(child1.pages)

    # Second continuation (+20) with only 8 URLs remaining -> fetches 8 and exhausts frontier
    crawler_next = WebsiteCrawlerV2(snapshot_store=store, budget=CrawlBudget(max_pages=20))
    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler_next, "_fetch_robots_txt", return_value=(None, "Default allow")), \
         patch.object(crawler_next, "_discover_sitemap_urls", return_value=[]), \
         patch.object(crawler_next, "_fetch_page", side_effect=fake_fetch):
        res2 = crawler_next.crawl_website(
            candidate_id="cand:domain:synth-tecno.com",
            canonical_domain="synth-tecno.com",
            company_name="Synth Tecnoengineering",
            resume_snapshot_id=res1.snapshot_id,
        )

    assert res2.status == "complete"
    assert res2.continuation_status == "frontier_exhausted"
    assert res2.previous_pages_count == 38
    assert res2.newly_fetched_count == 8
    assert res2.pages_succeeded == 46
    assert res2.remaining_urls_count == 0
    assert len(fetched_urls) == 28  # Zero recrawls of prior 18 or earlier 20

    # Third continuation on exhausted frontier -> preserves active snapshot, zero new snapshot
    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler_next, "_fetch_robots_txt", return_value=(None, "Default allow")), \
         patch.object(crawler_next, "_discover_sitemap_urls", return_value=[]), \
         patch.object(crawler_next, "_fetch_page", side_effect=fake_fetch):
        res3 = crawler_next.crawl_website(
            candidate_id="cand:domain:synth-tecno.com",
            canonical_domain="synth-tecno.com",
            company_name="Synth Tecnoengineering",
            resume_snapshot_id=res2.snapshot_id,
        )

    assert res3.status == "complete"
    assert res3.continuation_status == "frontier_exhausted"
    assert res3.newly_fetched_count == 0
    assert res3.snapshot_id == res2.snapshot_id


# ---------------------------------------------------------------------------
# 2. Failure Classification, Retry-After, Retry Cap, & Failed Page Isolation
# ---------------------------------------------------------------------------

def test_transient_503_recovery_with_retry_after_and_terminal_404_isolation(tmp_path: Path):
    store = ResearchSnapshotStore(db_path=tmp_path / "retry.sqlite3")
    clock_box = [1_700_000_000.0]
    attempt_log: Dict[str, int] = {}

    def fake_fetch(url: str, page_type: str, authorized_domain: Optional[str] = None) -> PageFetchResult:
        attempt_log[url] = attempt_log.get(url, 0) + 1
        if url.rstrip("/") == "https://retry-eng.example":
            return _make_valid_fetch(
                url,
                "Home page of Retry Engineering with links to services, missing page, and flaky page.",
                links=[
                    {"href": "/missing-404", "text": "Missing"},
                    {"href": "/flaky-503", "text": "Flaky"},
                    {"href": "/healthy-service", "text": "Healthy"},
                ],
            )
        if url.endswith("/missing-404"):
            return _make_http_error_fetch(url, 404)
        if url.endswith("/flaky-503"):
            if attempt_log[url] == 1:
                return _make_http_error_fetch(url, 503, retry_after="30")
            return _make_valid_fetch(url, "Recovered MEP engineering service details after transient 503.")
        return _make_valid_fetch(url, "Healthy structural engineering service page.")

    crawler = WebsiteCrawlerV2(snapshot_store=store, budget=CrawlBudget(max_pages=10, max_retries_per_url=3))
    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler, "_fetch_robots_txt", return_value=(None, "Default allow")), \
         patch.object(crawler, "_discover_sitemap_urls", return_value=[]), \
         patch.object(crawler, "_fetch_page", side_effect=fake_fetch):
        r1 = crawler.crawl_website(
            candidate_id="cand:domain:retry-eng.example",
            canonical_domain="retry-eng.example",
            company_name="Retry Eng",
            clock_fn=lambda: clock_box[0],
        )

        # Failed 404 and 503 did NOT prevent fetching /healthy-service
        assert r1.pages_succeeded == 2
        assert r1.retry_eligible_failures_count == 1
        assert r1.terminal_failures_count == 1

        # Immediate continuation before 30s Retry-After -> no_eligible_pending, preserves snapshot
        r2 = crawler.crawl_website(
            candidate_id="cand:domain:retry-eng.example",
            canonical_domain="retry-eng.example",
            company_name="Retry Eng",
            resume_snapshot_id=r1.snapshot_id,
            clock_fn=lambda: clock_box[0] + 5.0,
        )
        assert r2.continuation_status == "no_eligible_pending"
        assert r2.snapshot_id == r1.snapshot_id

        # Advance mocked clock past 30s Retry-After -> /flaky-503 retries and succeeds; /missing-404 NOT retried
        clock_box[0] += 35.0
        r3 = crawler.crawl_website(
            candidate_id="cand:domain:retry-eng.example",
            canonical_domain="retry-eng.example",
            company_name="Retry Eng",
            resume_snapshot_id=r1.snapshot_id,
            clock_fn=lambda: clock_box[0],
        )
        assert r3.continuation_status == "frontier_exhausted"
        assert r3.newly_fetched_count == 1
        assert r3.pages_succeeded == 3
        assert attempt_log["https://retry-eng.example/missing-404"] == 1
        assert attempt_log["https://retry-eng.example/flaky-503"] == 2


def test_retry_limit_enforcement_stops_after_max_retries():
    err_cls, f_st, retry_el, next_iso = classify_retrieval_failure(
        http_status=503, attempt_count=3, max_retry_attempts=3, now_ts=1_700_000_000.0
    )
    assert err_cls == RetrievalErrorClass.HTTP_5XX
    assert f_st == FrontierState.TRANSIENT_FAILURE
    assert retry_el is False
    assert next_iso is None


# ---------------------------------------------------------------------------
# 3. Missing/Mismatched Snapshot, Legacy Without Links, Failed Run Preserves Active
# ---------------------------------------------------------------------------

def test_missing_and_mismatched_snapshot_and_legacy_no_links_and_failed_run_safety(tmp_path: Path):
    store = ResearchSnapshotStore(db_path=tmp_path / "safety.sqlite3")
    crawler = WebsiteCrawlerV2(snapshot_store=store, budget=CrawlBudget(max_pages=5))

    with patch("sales_engine.research.website_crawler.validate_public_url"):
        r_miss = crawler.crawl_website(
            candidate_id="cand:domain:alpha.it",
            canonical_domain="alpha.it",
            company_name="Alpha",
            resume_snapshot_id="snap_does_not_exist",
        )
        assert r_miss.continuation_status == "snapshot_missing"

    # Seed snapshot for beta.it with 1 page and 0 links (legacy without continuation metadata)
    now = datetime.now(timezone.utc).isoformat()
    beta_snap = store.create_snapshot(
        candidate_id="cand:domain:beta.it",
        canonical_domain="beta.it",
        company_name="Beta",
        pages=[
            PageEvidence(
                snapshot_id="",
                evidence_id="EV_01",
                requested_url="https://beta.it/",
                resolved_url="https://beta.it/",
                page_type="ABOUT_COMPANY",
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at=now,
                title="Beta Engineering",
                meta_description=None,
                content_sha256="abc123",
                cleaned_text="Beta Engineering provides BIM and civil engineering services in Milan.",
                links=[],
            )
        ],
        research_status="partial",
    )

    # Cross-candidate mismatch rejected
    with patch("sales_engine.research.website_crawler.validate_public_url"):
        r_mis = crawler.crawl_website(
            candidate_id="cand:domain:alpha.it",
            canonical_domain="alpha.it",
            company_name="Alpha",
            resume_snapshot_id=beta_snap.snapshot_id,
        )
        assert r_mis.continuation_status == "snapshot_mismatch"

    # Legacy snapshot without outgoing links reports limitation and preserves active snapshot
    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler, "_fetch_robots_txt", return_value=(None, "Default allow")), \
         patch.object(crawler, "_discover_sitemap_urls", return_value=[]):
        r_leg = crawler.crawl_website(
            candidate_id="cand:domain:beta.it",
            canonical_domain="beta.it",
            company_name="Beta",
            resume_snapshot_id=beta_snap.snapshot_id,
        )
        assert r_leg.continuation_status == "frontier_exhausted"
        assert r_leg.snapshot_id == beta_snap.snapshot_id
        assert r_leg.legacy_limitation_note is not None

    # Failed continuation (all pending URLs return 404) preserves active usable snapshot
    store.upsert_frontier_entries(
        [
            CrawlFrontierEntry(
                candidate_id="cand:domain:beta.it",
                authorized_domain="beta.it",
                normalized_url="https://beta.it/broken-link",
                original_url="https://beta.it/broken-link",
                frontier_state=FrontierState.PENDING.value,
            )
        ]
    )
    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler, "_fetch_robots_txt", return_value=(None, "Default allow")), \
         patch.object(crawler, "_discover_sitemap_urls", return_value=[]), \
         patch.object(crawler, "_fetch_page", return_value=_make_http_error_fetch("https://beta.it/broken-link", 404)):
        r_fail = crawler.crawl_website(
            candidate_id="cand:domain:beta.it",
            canonical_domain="beta.it",
            company_name="Beta",
            resume_snapshot_id=beta_snap.snapshot_id,
        )
        assert r_fail.newly_fetched_count == 0
        assert r_fail.snapshot_id == beta_snap.snapshot_id


# ---------------------------------------------------------------------------
# 4. Concurrency Lock, Stale Run Recovery, Duplicate URL Prevention, 02B-01 Quality, SSRF & Robots
# ---------------------------------------------------------------------------

def test_concurrency_lock_stale_run_recovery_duplicate_prevention_and_quality_retention(tmp_path: Path):
    store = ResearchSnapshotStore(db_path=tmp_path / "conc.sqlite3")
    cid = "cand:domain:conc.example"

    # 1. Simulate stale interrupted run -> reclaimed on restart
    run_id = store.start_crawl_run(
        candidate_id=cid,
        authorized_domain="conc.example",
        parent_snapshot_id=None,
        requested_max_pages=20,
    )
    with sqlite3.connect(str(tmp_path / "conc.sqlite3")) as conn:
        conn.execute(
            "UPDATE crawl_continuation_runs SET updated_at = '2020-01-01T00:00:00+00:00' WHERE run_id = ?;",
            (run_id,),
        )
        conn.commit()
    reclaimed = store.reclaim_interrupted_crawl_runs(cid, stale_after_seconds=60.0)
    assert reclaimed == 1

    # 2. Concurrent Continue Crawl blocked safely while lock is held
    assert acquire_crawl_lock(cid) is True
    try:
        crawler = WebsiteCrawlerV2(snapshot_store=store)
        r_busy = crawler.crawl_website(candidate_id=cid, canonical_domain="conc.example", company_name="Conc")
        assert r_busy.continuation_status == "concurrent_busy"
    finally:
        release_crawl_lock(cid)

    # 3. Duplicate URL insertion never downgrades RETRIEVED -> PENDING
    e_ret = CrawlFrontierEntry(
        candidate_id=cid,
        authorized_domain="conc.example",
        normalized_url="https://conc.example/about",
        original_url="https://conc.example/about",
        frontier_state=FrontierState.RETRIEVED.value,
    )
    store.upsert_frontier_entries([e_ret], allow_state_overwrite=True)
    e_dup = CrawlFrontierEntry(
        candidate_id=cid,
        authorized_domain="conc.example",
        normalized_url="https://conc.example/about",
        original_url="https://conc.example/about?utm_source=test",
        frontier_state=FrontierState.PENDING.value,
    )
    inserted = store.upsert_frontier_entries([e_dup], allow_state_overwrite=False)
    assert inserted == 0
    rows = store.list_frontier_entries(cid, "conc.example")
    assert len(rows) == 1 and rows[0].frontier_state == FrontierState.RETRIEVED.value

    # 4. 02B-01 quality retention: TITLE_ONLY saved as INCOMPLETE_EXTRACTION, not usable content
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(["User-agent: *", "Disallow: /private"])

    def fake_fetch_q(url: str, page_type: str, authorized_domain: Optional[str] = None) -> PageFetchResult:
        if url.rstrip("/") == "https://conc.example":
            return _make_title_only_fetch(url, "Conc Title Only")
        return _make_valid_fetch(
            url,
            "Usable BIM engineering coordination and Revit MEP modeling services for commercial buildings.",
        )

    crawler2 = WebsiteCrawlerV2(snapshot_store=store, budget=CrawlBudget(max_pages=5))
    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler2, "_fetch_robots_txt", return_value=(rp, "Parsed")), \
         patch.object(crawler2, "_discover_sitemap_urls", return_value=["https://conc.example/private/secret", "https://conc.example/services"]), \
         patch.object(crawler2, "_fetch_page", side_effect=fake_fetch_q):
        r_q = crawler2.crawl_website(candidate_id=cid, canonical_domain="conc.example", company_name="Conc")

    assert r_q.incomplete_extraction_count == 1
    assert r_q.usable_content_count == 1
    summary = store.get_frontier_summary(cid, "conc.example")
    assert summary["security_blocked_count"] == 1  # /private/secret blocked by robots.txt
    assert summary["incomplete_extraction_count"] == 1

    # 5. SSRF protection retained
    res_ssrf = crawler2._fetch_page("http://127.0.0.1/admin", "general", authorized_domain="conc.example")
    assert res_ssrf.status == "BLOCKED_UNSAFE"
