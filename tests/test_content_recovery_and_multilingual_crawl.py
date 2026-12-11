"""
tests/test_content_recovery_and_multilingual_crawl.py
PHASE-02B-04: Focused synthetic QA for bounded content recovery (static first +
fail-closed optional browser rendering contract), network-level rendering security,
frozen Knowledge + Multilingual Vocabulary runtime wiring, and deterministic
5-language URL prioritization across synthetic six-company fixtures.

NOTE: Browser rendering tests use a MOCKED browser adapter only (zero real browser
processes, zero live HTTP/DNS, zero paid AI/Brave calls).
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest

from sales_engine.research.company_research_service import PageFetchResult
from sales_engine.research.content_extraction import (
    ExtractionQualityStatus,
    extract_html_content_with_quality,
)
from sales_engine.research.content_recovery import (
    BaseBrowserRenderingAdapter,
    BoundedContentRecoveryService,
    BrowserRenderingPolicy,
    attempt_static_content_recovery,
    get_local_browser_rendering_availability,
    validate_browser_network_request,
)
from sales_engine.research.multilingual_prioritizer import (
    resolve_frozen_crawl_context,
    score_frontier_url_intelligently,
)
from sales_engine.research.research_store import ResearchSnapshotStore
from sales_engine.research.website_crawler import CrawlBudget, WebsiteCrawlerV2


class _MockedBrowserAdapter(BaseBrowserRenderingAdapter):
    """Explicitly mocked local browser adapter for isolated unit/QA testing only."""

    is_mocked = True

    def __init__(self, html_to_return: Optional[str] = None, req_count: int = 2, error: Optional[str] = None):
        self.html_to_return = html_to_return
        self.req_count = req_count
        self.error = error
        self.calls = 0

    def render_url(self, url, *, authorized_domain, policy, request_validator) -> Tuple[Optional[str], int, Optional[str]]:
        self.calls += 1
        return self.html_to_return, self.req_count, self.error


# ---------------------------------------------------------------------------
# 1. Static Recovery First, Valid Static Skips Recovery, Disabled Default Renderer
# ---------------------------------------------------------------------------

def test_valid_static_skips_recovery_and_static_json_islands_recover_without_js():
    # 1. Valid static content skips recovery completely
    svc = BoundedContentRecoveryService()
    skip_res = svc.recover_page(
        url="https://eng.example/services",
        authorized_domain="eng.example",
        raw_html="<html><body><main><p>Structural engineering and Revit BIM modeling.</p></main></body></html>",
        http_status=200,
        original_retrieval_status="FETCH_SUCCESS",
        original_extraction_quality=ExtractionQualityStatus.CONTENT_VALID.value,
    )
    assert skip_res.recovery_succeeded is False
    assert "skipped" in (skip_res.recovery_failure_reason or "").lower()

    # 2. Studio Alzati-style empty body WITH embedded __NEXT_DATA__ recovers statically (0 JS, 0 network)
    next_data_html = """
    <html>
    <head><title>Studio Synth Alzati</title></head>
    <body>
      <div id="__next"></div>
      <script id="__NEXT_DATA__" type="application/json">
        {"props":{"pageProps":{"about":"Studio Synth Alzati provides structural engineering, seismic retrofitting, and executive BIM design services in Northern Italy.","email":"info@synth-alzati.it"}}}
      </script>
    </body>
    </html>
    """
    rep = attempt_static_content_recovery(
        next_data_html,
        url="https://synth-alzati.it/",
        original_extraction_quality=ExtractionQualityStatus.RENDERING_SUSPECTED.value,
    )
    assert rep.recovery_succeeded is True
    assert rep.recovery_method == "static_embedded_json"
    assert rep.recovery_quality == ExtractionQualityStatus.CONTENT_VALID.value
    assert rep.network_request_count == 0
    assert "seismic retrofitting" in rep.recovered_text.lower()

    # 3. Bare short meta description alone is NOT treated as complete company research
    meta_only_html = """
    <html>
    <head><title>Studio Synth</title><meta name="description" content="Studio di ingegneria"></head>
    <body></body>
    </html>
    """
    rep_meta = attempt_static_content_recovery(
        meta_only_html,
        url="https://synth-alzati.it/about",
        original_extraction_quality=ExtractionQualityStatus.TITLE_ONLY.value,
    )
    assert rep_meta.recovery_succeeded is False


# ---------------------------------------------------------------------------
# 2. Rendering Availability, Security Prerequisite & Network Request Policy
# ---------------------------------------------------------------------------

def test_browser_rendering_disabled_by_default_and_blocks_unsafe_network_requests():
    # Default policy: disabled
    avail_default = get_local_browser_rendering_availability(BrowserRenderingPolicy())
    assert avail_default.can_render is False
    assert avail_default.status == "DISABLED_BY_POLICY"

    # Enabled WITHOUT connection-time DNS guard -> MUST remain disabled!
    avail_unsafe = get_local_browser_rendering_availability(
        BrowserRenderingPolicy(enabled=True, connection_time_dns_guard_verified=False)
    )
    assert avail_unsafe.can_render is False
    assert avail_unsafe.status == "DISABLED_SECURITY_PREREQUISITE"
    assert "DNS rebinding" in (avail_unsafe.blocker_reason or "")

    # Network-level request policy: blocks third-party, WebSockets, service workers, file://, metadata, private IP
    ok_same, _ = validate_browser_network_request(
        "https://synth-bhive.group/assets/app.js", "synth-bhive.group", resource_type="script", validate_dns=False
    )
    assert ok_same is True

    for bad_url, kwargs in [
        ("https://thirdparty-tracker.com/pixel.js", {"resource_type": "script", "validate_dns": False}),
        ("https://synth-bhive.group/ws", {"is_websocket": True, "validate_dns": False}),
        ("https://synth-bhive.group/sw.js", {"is_service_worker": True, "validate_dns": False}),
        ("file:///etc/passwd", {"validate_dns": False}),
        ("http://169.254.169.254/latest/meta-data/", {"validate_dns": False}),
        ("http://127.0.0.1/admin", {"validate_dns": False}),
        ("https://user:pass@synth-bhive.group/", {"validate_dns": False}),
    ]:
        ok, err = validate_browser_network_request(bad_url, "synth-bhive.group", **kwargs)
        assert ok is False and err


# ---------------------------------------------------------------------------
# 3. Mocked Bounded Browser Recovery: Limits, No Loops, Failed Recovery Safety
# ---------------------------------------------------------------------------

def test_mocked_browser_recovery_enforces_limits_no_loops_and_counts_network_budget(tmp_path: Path):
    """Explicitly MOCKED browser adapter QA (does not claim real browser verification)."""
    pol = BrowserRenderingPolicy(
        enabled=True,
        connection_time_dns_guard_verified=True,  # Explicitly mocked test flag
        max_rendered_pages_per_crawl=1,
        total_rendering_runtime_seconds=10.0,
        max_browser_network_requests=5,
    )
    mock_adapter = _MockedBrowserAdapter(
        html_to_return="<html><head><title>Recovered</title></head><body><main><p>Recovered BIM MEP coordination, Revit structural design, and HVAC engineering services for hospitals.</p></main></body></html>",
        req_count=2,
    )
    svc = BoundedContentRecoveryService(policy=pol, browser_adapter=mock_adapter)

    # First JS-shell URL recovers cleanly via mocked adapter
    r1 = svc.recover_page(
        url="https://synth-alzati.it/",
        authorized_domain="synth-alzati.it",
        raw_html="<html><head><title>Alzati</title></head><body><div id='root'></div></body></html>",
        http_status=200,
        original_retrieval_status="FETCH_SUCCESS",
        original_extraction_quality=ExtractionQualityStatus.RENDERING_SUSPECTED.value,
    )
    assert r1.recovery_succeeded is True
    assert r1.recovery_method == "local_browser_rendering"
    assert r1.is_mocked_renderer is True
    assert r1.network_request_count == 2
    assert mock_adapter.calls == 1

    # Same URL cannot enter a repeated recovery loop
    r_loop = svc.recover_page(
        url="https://synth-alzati.it/",
        authorized_domain="synth-alzati.it",
        raw_html="<html><body></body></html>",
        http_status=200,
        original_retrieval_status="FETCH_SUCCESS",
        original_extraction_quality=ExtractionQualityStatus.TITLE_ONLY.value,
    )
    assert r_loop.recovery_succeeded is False
    assert "already attempted" in (r_loop.recovery_failure_reason or "").lower()
    assert mock_adapter.calls == 1

    # Second distinct URL hits max_rendered_pages_per_crawl=1 cap
    r2 = svc.recover_page(
        url="https://synth-alzati.it/servizi",
        authorized_domain="synth-alzati.it",
        raw_html="<html><body><div id='root'></div></body></html>",
        http_status=200,
        original_retrieval_status="FETCH_SUCCESS",
        original_extraction_quality=ExtractionQualityStatus.RENDERING_SUSPECTED.value,
    )
    assert r2.recovery_succeeded is False
    assert "page limit reached" in (r2.recovery_failure_reason or "").lower()
    assert mock_adapter.calls == 1


# ---------------------------------------------------------------------------
# 4. Multilingual Runtime Wiring & Six-Company Synthetic Prioritization
# ---------------------------------------------------------------------------

def test_multilingual_vocabulary_runtime_prioritization_across_five_languages_and_six_benchmarks():
    ctx = resolve_frozen_crawl_context()
    assert ctx.provenance["runtime_wired"] is True
    assert ctx.provenance["vocabulary_concept_count"] == 55

    # Tecnoengineering-style: BIM/engineering URL strictly outranks privacy boilerplate
    s_bim, d_bim = score_frontier_url_intelligently(
        url="https://synth-tecno.com/bim-revit-mep",
        page_type="BIM_CAPABILITIES",
        depth=1,
        intelligence_ctx=ctx,
    )
    s_priv, _ = score_frontier_url_intelligently(
        url="https://synth-tecno.com/privacy-policy",
        page_type="LEGAL",
        depth=1,
        intelligence_ctx=ctx,
    )
    assert s_bim > s_priv
    assert len(d_bim["matched_concepts"]) >= 1

    # GE-Group-style & non-BIM engineering: structural/MEP page scores high WITHOUT BIM keyword!
    s_non_bim, _ = score_frontier_url_intelligently(
        url="https://synth-ge.de/leistungen/tragwerksplanung",
        page_type="SERVICES",
        depth=1,
        anchor_text="Tragwerksplanung und Hochbau",
        intelligence_ctx=ctx,
    )
    assert s_non_bim >= 65

    # Lylian Ollivier-style (French): /agence & /realisations score high
    s_fr_agence, _ = score_frontier_url_intelligently(
        url="https://synth-ollivier.fr/agence-ingenierie",
        page_type="ABOUT_COMPANY",
        depth=1,
        intelligence_ctx=ctx,
    )
    s_fr_proj, _ = score_frontier_url_intelligently(
        url="https://synth-ollivier.fr/realisations",
        page_type="PROJECTS",
        depth=1,
        intelligence_ctx=ctx,
    )
    assert s_fr_agence >= 70 and s_fr_proj >= 55

    # Dutch (NL) engineering services
    s_nl, _ = score_frontier_url_intelligently(
        url="https://synth-nl.nl/diensten/installatietechniek",
        page_type="SERVICES",
        depth=1,
        intelligence_ctx=ctx,
    )
    assert s_nl >= 65

    # Proget Impianti-style: repeated geographic service slugs demoted so projects/certifications/careers rank higher
    s_geo_dup, d_geo = score_frontier_url_intelligently(
        url="https://synth-proget.it/servizi-bergamo",
        page_type="SERVICES",
        depth=1,
        intelligence_ctx=ctx,
        existing_geo_service_count=5,
    )
    s_proj_missing, _ = score_frontier_url_intelligently(
        url="https://synth-proget.it/progetti",
        page_type="PROJECTS",
        depth=1,
        intelligence_ctx=ctx,
        missing_categories={"PROJECTS", "CONTACT"},
        existing_geo_service_count=5,
    )
    s_cert, _ = score_frontier_url_intelligently(
        url="https://synth-proget.it/certificazioni-iso-9001",
        page_type="ABOUT_COMPANY",
        depth=1,
        intelligence_ctx=ctx,
        existing_geo_service_count=5,
    )
    assert "repeated_geo_service_demoted" in d_geo["reasons"]
    assert s_proj_missing > s_geo_dup
    assert s_cert > s_geo_dup


def test_crawler_end_to_end_frozen_context_provenance_and_static_recovery(tmp_path: Path):
    store = ResearchSnapshotStore(db_path=tmp_path / "e2e_02b04.sqlite3")
    mock_session = MagicMock()
    mock_ctx = MagicMock()
    mock_ctx.provenance.model_dump.return_value = {
        "snapshot_id": "kb_snap_v25",
        "approval_revision": 3,
        "freshness_status": "fresh",
    }
    mock_session.get_crawler_context.return_value = mock_ctx

    # Home page has JS-shell <div id="__next"> + static __NEXT_DATA__ JSON -> recovered statically during crawl!
    def fake_fetch(url: str, page_type: str, authorized_domain: Optional[str] = None) -> PageFetchResult:
        html = """
        <html>
        <head><title>Synth Alzati</title></head>
        <body>
          <div id="__next"></div>
          <script id="__NEXT_DATA__" type="application/json">
            {"props":{"pageProps":{"company":"Synth Alzati Srl","description":"Civil engineering, structural design, and BIM coordination services in Milan Italy."}}}
          </script>
        </body>
        </html>
        """
        rep = extract_html_content_with_quality(html, url=url, http_status=200)
        res = PageFetchResult(url=url, page_type="ABOUT_COMPANY", status="FETCH_SUCCESS")
        res.http_status = 200
        res.raw_html = html
        res.title = rep.title
        res.text_content = rep.extracted_body_text
        res.extraction_quality_status = rep.quality_status.value
        res.extraction_quality_json = rep.to_metadata_dict()
        res.body_content_sha256 = rep.body_content_sha256
        res.raw_response_sha256 = rep.raw_response_sha256
        return res

    crawler = WebsiteCrawlerV2(snapshot_store=store, budget=CrawlBudget(max_pages=3))
    with patch("sales_engine.research.website_crawler.validate_public_url"), \
         patch.object(crawler, "_fetch_robots_txt", return_value=(None, "Default allow")), \
         patch.object(crawler, "_discover_sitemap_urls", return_value=[]), \
         patch.object(crawler, "_fetch_page", side_effect=fake_fetch):
        summary = crawler.crawl_website(
            candidate_id="cand:domain:synth-alzati.it",
            canonical_domain="synth-alzati.it",
            company_name="Synth Alzati",
            knowledge_session=mock_session,
        )

    assert mock_session.get_crawler_context.call_count == 1  # Resolved ONCE per crawl
    assert summary.recovery_attempted_count == 1
    assert summary.recovery_succeeded_count == 1
    assert summary.usable_content_count == 1
    assert summary.knowledge_provenance["snapshot_id"] == "kb_snap_v25"
    assert summary.rendering_availability["can_render"] is False
