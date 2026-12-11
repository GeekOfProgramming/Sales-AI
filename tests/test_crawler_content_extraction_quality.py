"""
tests/test_crawler_content_extraction_quality.py
PHASE-02B-01: Focused synthetic QA for deterministic HTML content extraction,
extraction quality classification, safe content hashing, legacy snapshot
compatibility, additive SQLite migration, and zero-spend AI eligibility gating.
Zero live HTTP, zero live Gemini/Brave calls, zero JS execution.
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sales_engine.research.content_extraction import (
    ExtractionQualityStatus,
    assess_page_evidence_quality,
    extract_html_content_with_quality,
)
from sales_engine.research.research_store import (
    AnalysisChunkRecord,
    PageEvidence,
    ResearchSnapshot,
    ResearchSnapshotStore,
)
from sales_engine.research.company_analysis_service import (
    estimate_analysis_preflight,
    execute_company_analysis,
    select_pages_for_analysis,
)
from sales_engine.research.pricing_config import generate_analysis_auth_token
from sales_engine.research.website_crawler import WebsiteCrawlerV2


# ---------------------------------------------------------------------------
# 1. Deterministic HTML Extraction & Quality Classification
# ---------------------------------------------------------------------------

def test_normal_engineering_html_preserves_body_and_footer_contact_facts():
    html = """
    <html lang="it">
    <head>
      <title>Alfa Ingegneria S.r.l. - Progettazione BIM</title>
      <meta name="description" content="Studio di ingegneria strutturale e BIM a Milano.">
    </head>
    <body>
      <header><nav><a href="/">Home</a> <a href="/servizi">Servizi</a> <a href="/contatti">Contatti</a></nav></header>
      <div class="cookie-banner">Accept all cookies. Privacy policy.</div>
      <main>
        <h1>Servizi di Ingegneria Strutturale e Coordinamento BIM</h1>
        <p>Offriamo progettazione esecutiva, modellazione Revit MEP e coordinamento multidisciplinare IFC per edifici industriali e infrastrutture.</p>
      </main>
      <footer>
        <p>All rights reserved 2026 Alfa Ingegneria</p>
        <p>Contatti: info@alfaingegneria.it | Tel: +39 02 55443322 | P.IVA 01234567890</p>
      </footer>
    </body>
    </html>
    """
    rep = extract_html_content_with_quality(html, url="https://alfaingegneria.it/servizi", http_status=200)
    assert rep.quality_status == ExtractionQualityStatus.CONTENT_VALID
    assert rep.is_ai_eligible is True
    assert rep.needs_recovery is False
    assert rep.body_content_sha256 is not None
    assert rep.raw_response_sha256 is not None
    assert rep.has_unique_contact_or_identity_facts is True
    assert "progettazione esecutiva" in rep.extracted_body_text.lower()
    assert "info@alfaingegneria.it" in rep.extracted_body_text
    assert "01234567890" in rep.extracted_body_text
    assert "accept all cookies" not in rep.extracted_body_text.lower()
    assert len(rep.links) == 3


def test_title_only_html_classified_title_only_and_body_sha_is_none():
    html = """
    <html>
    <head><title>Studio Alzati - Ingegneria Civile</title></head>
    <body></body>
    </html>
    """
    rep = extract_html_content_with_quality(html, url="https://example-studio.it/", http_status=200)
    assert rep.quality_status == ExtractionQualityStatus.TITLE_ONLY
    assert rep.is_ai_eligible is False
    assert rep.needs_recovery is True
    assert rep.extracted_body_chars == 0
    assert rep.body_content_sha256 is None
    assert rep.title == "Studio Alzati - Ingegneria Civile"


def test_empty_body_without_title_classified_empty_body():
    html = "<html><head></head><body>   </body></html>"
    rep = extract_html_content_with_quality(html, url="https://example-empty.it/", http_status=200)
    assert rep.quality_status == ExtractionQualityStatus.EMPTY_BODY
    assert rep.is_ai_eligible is False
    assert rep.needs_recovery is True
    assert rep.body_content_sha256 is None


def test_js_dependent_shell_classified_rendering_suspected_without_executing_js():
    html = """
    <html>
    <head><title>BIM Engineering Portal</title></head>
    <body>
      <div id="root"></div>
      <noscript>You need to enable JavaScript to run this app.</noscript>
      <script>window.__EXPLOIT__ = true; throw new Error("must never execute");</script>
      <script src="/static/bundle.js"></script>
    </body>
    </html>
    """
    rep = extract_html_content_with_quality(html, url="https://spa-engineering.example/", http_status=200)
    assert rep.quality_status == ExtractionQualityStatus.RENDERING_SUSPECTED
    assert rep.is_ai_eligible is False
    assert rep.needs_recovery is True
    assert rep.body_content_sha256 is None
    assert "__EXPLOIT__" not in rep.extracted_body_text


def test_soft_error_http_200_classified_extraction_failed():
    html = """
    <html>
    <head><title>Pagina non trovata</title></head>
    <body><main><h1>Error 404 - Pagina non trovata</h1><p>La pagina richiesta non esiste.</p></main></body>
    </html>
    """
    rep = extract_html_content_with_quality(html, url="https://example.it/old-page", http_status=200)
    assert rep.quality_status == ExtractionQualityStatus.EXTRACTION_FAILED
    assert rep.is_ai_eligible is False
    assert rep.needs_recovery is True
    assert rep.body_content_sha256 is None


def test_repeated_nav_cookie_footer_boilerplate_only_classified_boilerplate_only():
    html = """
    <html>
    <head><title>Example Corp</title></head>
    <body>
      <nav><a href="/">Home</a><a href="/about">About</a></nav>
      <div id="cookie-consent">Accept all cookies and privacy policy</div>
      <main><p>All rights reserved. Cookie policy.</p></main>
      <footer><p>Powered by CMS</p></footer>
    </body>
    </html>
    """
    rep = extract_html_content_with_quality(html, url="https://boilerplate.example/", http_status=200)
    assert rep.quality_status == ExtractionQualityStatus.BOILERPLATE_ONLY
    assert rep.is_ai_eligible is False
    assert rep.needs_recovery is True
    assert rep.body_content_sha256 is None


def test_short_meaningful_contact_page_remains_content_valid():
    """Never reject short meaningful contact pages via a fixed char-count threshold."""
    html = """
    <html>
    <head><title>Contatti</title></head>
    <body>
      <main><p>info@studiobeta.it | +39 02 1234567 | P.IVA 09876543210</p></main>
    </body>
    </html>
    """
    rep = extract_html_content_with_quality(html, url="https://studiobeta.it/contatti", http_status=200)
    assert rep.quality_status == ExtractionQualityStatus.CONTENT_VALID
    assert rep.is_ai_eligible is True
    assert rep.has_unique_contact_or_identity_facts is True
    assert rep.body_content_sha256 is not None


def test_json_ld_structured_metadata_preserved_and_multilingual_content_valid():
    html = """
    <html>
    <head>
      <title>Ingenieurbüro Nord GmbH</title>
      <script type="application/ld+json">
        {"@context":"https://schema.org","@type":"Organization","name":"Ingenieurbüro Nord GmbH","email":"kontakt@ing-nord.de"}
      </script>
    </head>
    <body>
      <main>
        <h1>Tragwerksplanung, BIM-Koordination und TGA-Engineering</h1>
        <p>Wir planen komplexe Hochbau- und Infrastrukturprojekte in Deutschland, Frankreich und den Niederlanden mit Revit und IFC.</p>
      </main>
    </body>
    </html>
    """
    rep = extract_html_content_with_quality(html, url="https://ing-nord.de/leistungen", http_status=200)
    assert rep.quality_status == ExtractionQualityStatus.CONTENT_VALID
    assert len(rep.structured_data) == 1
    assert rep.structured_data[0]["name"] == "Ingenieurbüro Nord GmbH"
    assert "tragwerksplanung" in rep.extracted_body_text.lower()


# ---------------------------------------------------------------------------
# 2. Studio Alzati-Style Synthetic Reproduction & Safe Content Hashing
# ---------------------------------------------------------------------------

def _make_studio_alzati_style_snapshot(candidate_id: str = "cand:domain:synth-alzati.it") -> ResearchSnapshot:
    now = datetime.now(timezone.utc).isoformat()
    # 8 FETCH_SUCCESS pages: 5 sharing identical title, 3 distinct titles, all title-only HTML
    urls_and_titles = [
        ("https://synth-alzati.it/", "Studio Synth - Ingegneria"),
        ("https://synth-alzati.it/chi-siamo", "Studio Synth - Ingegneria"),
        ("https://synth-alzati.it/servizi", "Studio Synth - Ingegneria"),
        ("https://synth-alzati.it/progetti", "Studio Synth - Ingegneria"),
        ("https://synth-alzati.it/bim", "Studio Synth - Ingegneria"),
        ("https://synth-alzati.it/contatti", "Contatti | Studio Synth"),
        ("https://synth-alzati.it/privacy", "Privacy | Studio Synth"),
        ("https://synth-alzati.it/news", "News | Studio Synth"),
    ]
    pages = []
    for idx, (url, title) in enumerate(urls_and_titles, 1):
        html = f"<html><head><title>{title}</title></head><body></body></html>"
        rep = extract_html_content_with_quality(html, url=url, http_status=200)
        assert rep.quality_status == ExtractionQualityStatus.TITLE_ONLY
        non_elig_hash = hashlib.sha256(f"non_eligible:{rep.quality_status.value}:{url}".encode("utf-8")).hexdigest()
        pages.append(
            PageEvidence(
                snapshot_id="snap_synth_alzati",
                evidence_id=f"EV_{idx:02d}",
                requested_url=url,
                resolved_url=url,
                page_type="SERVICES",
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at=now,
                title=rep.title,
                meta_description=rep.meta_description,
                content_sha256=non_elig_hash,
                cleaned_text=rep.extracted_body_text,
                extraction_quality_status=rep.quality_status.value,
                extraction_quality_json=rep.to_metadata_dict(),
                body_content_sha256=rep.body_content_sha256,
                raw_response_sha256=rep.raw_response_sha256,
            )
        )
    return ResearchSnapshot(
        snapshot_id="snap_synth_alzati",
        candidate_id=candidate_id,
        canonical_domain="synth-alzati.it",
        company_name="Studio Synth",
        created_at=now,
        completed_at=now,
        crawler_version="2.1.0",
        parser_version="2.1.0",
        dataset_schema_version="1.0.0",
        research_status="complete",
        pages_attempted=8,
        pages_succeeded=8,
        content_checksum="checksum_synth_alzati",
        pages=pages,
    )


def test_studio_alzati_style_zero_false_duplicates_and_zero_ai_dispatch(tmp_path: Path):
    store = ResearchSnapshotStore(db_path=tmp_path / "research.sqlite3")
    snap = _make_studio_alzati_style_snapshot()
    persisted = store.create_snapshot(
        candidate_id=snap.candidate_id,
        canonical_domain=snap.canonical_domain,
        company_name=snap.company_name,
        pages=snap.pages,
        research_status="complete",
    )

    # 1. Verify selection & preflight
    selected, omitted, meta = select_pages_for_analysis(persisted)
    eq = meta["extraction_quality_summary"]
    assert len(selected) == 0
    assert eq["pages_retrieved"] == 8
    assert eq["usable_content_pages"] == 0
    assert eq["title_only_or_failed_pages"] == 8
    assert eq["valid_duplicate_pages"] == 0
    assert eq["needs_recovery_pages"] == 8
    assert eq["has_usable_content"] is False
    # Zero false "Exact duplicate page content" discards!
    assert all("Exact duplicate" not in reason for reason in omitted.values())
    assert all("TITLE_ONLY" in reason for reason in omitted.values())

    preflight = estimate_analysis_preflight(persisted)
    assert preflight["eligible_pages_count"] == 0
    assert preflight["chunks_count"] == 0
    assert preflight["actual_body_chars"] == 0
    assert preflight["serialized_prompt_chars"] == 0
    assert preflight["has_usable_content"] is False

    # 2. Verify AI eligibility gate stops BEFORE budget cycle, auth nonce, reservation, or Gemini call
    auth_token = generate_analysis_auth_token(
        candidate_id=persisted.candidate_id,
        snapshot_id=persisted.snapshot_id,
        provider="gemini",
        model="gemini-3.5-flash-lite",
        max_budget_usd=0.01,
    )
    spy_gw = MagicMock()
    rec = execute_company_analysis(
        candidate_id=persisted.candidate_id,
        snapshot=persisted,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        snapshot_store=store,
        gateway_override=spy_gw,
        require_auth=True,
        auth_token=auth_token,
    )
    assert rec.status == "FAILED"
    assert "Insufficient usable content" in (rec.diagnostic_info or "")
    assert rec.provider_calls_count == 0
    assert spy_gw.generate.call_count == 0

    # Zero budget cycles, zero attempt reservations, zero consumed nonces
    with sqlite3.connect(str(tmp_path / "research.sqlite3")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM research_budget_cycles;").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM research_attempt_reservations;").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM consumed_auth_nonces;").fetchone()[0] == 0


def test_distinct_service_pages_with_identical_titles_and_genuine_valid_duplicates():
    now = datetime.now(timezone.utc).isoformat()
    rep_a = extract_html_content_with_quality(
        "<html><head><title>Company Services</title></head><body><main><p>Structural engineering, seismic assessment, and Revit BIM modeling for hospitals and bridges.</p></main></body></html>",
        url="https://eng.example/services/structural",
    )
    rep_b = extract_html_content_with_quality(
        "<html><head><title>Company Services</title></head><body><main><p>MEP engineering, HVAC simulation, electrical coordination, and digital twin handover services.</p></main></body></html>",
        url="https://eng.example/services/mep",
    )
    # Exact duplicate of rep_b under a mirror URL
    rep_b_dup = extract_html_content_with_quality(
        "<html><head><title>Company Services Mirror</title></head><body><main><p>MEP engineering, HVAC simulation, electrical coordination, and digital twin handover services.</p></main></body></html>",
        url="https://eng.example/en/services/mep",
    )

    pages = []
    for idx, (url, rep) in enumerate(
        [
            ("https://eng.example/services/structural", rep_a),
            ("https://eng.example/services/mep", rep_b),
            ("https://eng.example/en/services/mep", rep_b_dup),
        ],
        1,
    ):
        pages.append(
            PageEvidence(
                snapshot_id="snap_dedup",
                evidence_id=f"EV_{idx:02d}",
                requested_url=url,
                resolved_url=url,
                page_type="SERVICES",
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at=now,
                title=rep.title,
                meta_description=rep.meta_description,
                content_sha256=rep.body_content_sha256 or "",
                cleaned_text=rep.extracted_body_text,
                extraction_quality_status=rep.quality_status.value,
                extraction_quality_json=rep.to_metadata_dict(),
                body_content_sha256=rep.body_content_sha256,
                raw_response_sha256=rep.raw_response_sha256,
            )
        )

    snap = ResearchSnapshot(
        snapshot_id="snap_dedup",
        candidate_id="cand:domain:eng.example",
        canonical_domain="eng.example",
        company_name="Eng Example",
        created_at=now,
        completed_at=now,
        crawler_version="2.1.0",
        parser_version="2.1.0",
        dataset_schema_version="1.0.0",
        research_status="complete",
        pages_attempted=3,
        pages_succeeded=3,
        content_checksum="chk_dedup",
        pages=pages,
    )
    selected, omitted, meta = select_pages_for_analysis(snap)
    assert len(selected) == 2
    assert meta["extraction_quality_summary"]["usable_content_pages"] == 2
    assert meta["extraction_quality_summary"]["valid_duplicate_pages"] == 1
    assert omitted["https://eng.example/en/services/mep"] == "Exact duplicate page content"


# ---------------------------------------------------------------------------
# 3. Additive Migration, Legacy Snapshot & Checkpoint Preservation, SSRF
# ---------------------------------------------------------------------------

def test_legacy_sqlite_migration_idempotent_and_preserves_legacy_pages_and_checkpoints(tmp_path: Path):
    db_path = tmp_path / "legacy_research.sqlite3"
    # Create a legacy schema WITHOUT the 4 new page_evidences columns
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE research_snapshots (
                snapshot_id TEXT PRIMARY KEY,
                candidate_id TEXT NOT NULL,
                canonical_domain TEXT NOT NULL,
                company_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                crawler_version TEXT NOT NULL,
                parser_version TEXT NOT NULL,
                dataset_schema_version TEXT NOT NULL,
                research_status TEXT NOT NULL,
                pages_attempted INTEGER NOT NULL DEFAULT 0,
                pages_succeeded INTEGER NOT NULL DEFAULT 0,
                content_checksum TEXT NOT NULL,
                diagnostic_info TEXT
            );
            CREATE TABLE page_evidences (
                page_id TEXT PRIMARY KEY,
                snapshot_id TEXT NOT NULL,
                evidence_id TEXT NOT NULL,
                page_order INTEGER NOT NULL,
                requested_url TEXT NOT NULL,
                resolved_url TEXT NOT NULL,
                page_type TEXT NOT NULL,
                http_status INTEGER NOT NULL,
                retrieval_status TEXT NOT NULL,
                retrieved_at TEXT NOT NULL,
                title TEXT,
                meta_description TEXT,
                content_sha256 TEXT NOT NULL,
                cleaned_text TEXT NOT NULL,
                compressed_raw_html BLOB,
                links_json TEXT,
                forms_json TEXT,
                structured_data_json TEXT,
                error_message TEXT
            );
            INSERT INTO research_snapshots VALUES (
                'snap_legacy_01', 'cand:domain:legacy.it', 'legacy.it', 'Legacy Srl',
                '2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z', '2.0.0', '2.0.0', '1.0.0',
                'complete', 2, 2, 'chk_legacy', 'legacy'
            );
            INSERT INTO page_evidences VALUES (
                'snap_legacy_01_EV_01', 'snap_legacy_01', 'EV_01', 1,
                'https://legacy.it/', 'https://legacy.it/', 'ABOUT_COMPANY', 200,
                'FETCH_SUCCESS', '2026-01-01T00:00:01Z', 'Legacy Srl', NULL,
                'hash_valid', 'Legacy Srl provides BIM coordination and civil engineering services.',
                NULL, '[]', '[]', '[]', NULL
            );
            INSERT INTO page_evidences VALUES (
                'snap_legacy_01_EV_02', 'snap_legacy_01', 'EV_02', 2,
                'https://legacy.it/empty-title', 'https://legacy.it/empty-title', 'SERVICES', 200,
                'FETCH_SUCCESS', '2026-01-01T00:00:02Z', 'Legacy Srl Title Only', NULL,
                'hash_title', 'Legacy Srl Title Only',
                NULL, '[]', '[]', '[]', NULL
            );
            """
        )

    # First & repeated initialization must be idempotent
    store = ResearchSnapshotStore(db_path=db_path)
    store_again = ResearchSnapshotStore(db_path=db_path)

    # Save a checkpoint to confirm historical checkpoints are preserved
    cp = AnalysisChunkRecord(
        chunk_record_id="cp_legacy_1",
        analysis_id="an_legacy_1",
        candidate_id="cand:domain:legacy.it",
        snapshot_id="snap_legacy_01",
        snapshot_checksum="chk_legacy",
        chunk_index=0,
        total_chunks=1,
        chunk_hash="ch_1",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        schema_version="2.1.0",
        prompt_version="2.1.0",
        status="COMPLETED",
        created_at="2026-01-01T00:02:00Z",
        proposed_fields={"company_name": {"value": "Legacy Srl"}},
    )
    store.save_chunk_checkpoint(cp)

    loaded = store_again.get_snapshot_by_id("snap_legacy_01")
    assert loaded is not None
    assert len(loaded.pages) == 2
    q0 = assess_page_evidence_quality(loaded.pages[0])
    q1 = assess_page_evidence_quality(loaded.pages[1])
    assert q0["quality_status"] == ExtractionQualityStatus.LEGACY_UNVERIFIED.value
    assert q0["is_ai_eligible"] is True
    assert q1["quality_status"] == ExtractionQualityStatus.TITLE_ONLY.value
    assert q1["is_ai_eligible"] is False

    # Checkpoint preserved intact
    cps = store_again.get_chunk_checkpoints(
        candidate_id="cand:domain:legacy.it",
        snapshot_id="snap_legacy_01",
        snapshot_checksum="chk_legacy",
    )
    assert len(cps) == 1
    assert cps[0].chunk_record_id == "cp_legacy_1"


def test_ssrf_protection_preserved_in_website_crawler_v2(tmp_path: Path):
    crawler = WebsiteCrawlerV2(snapshot_store=ResearchSnapshotStore(db_path=tmp_path / "ssrf.sqlite3"))
    res = crawler._fetch_page("http://127.0.0.1/internal", "general", authorized_domain="example.com")
    assert res.status == "BLOCKED_UNSAFE"
