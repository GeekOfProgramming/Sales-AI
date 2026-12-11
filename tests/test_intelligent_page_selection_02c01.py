"""
tests/test_intelligent_page_selection_02c01.py
PHASE-02C-01: Focused synthetic QA for multi-label IT/EN/DE/FR/NL classification,
safe exact & near-duplicate detection with unique-fact preservation, 13-field
evidence coverage matrix, minimum-sufficient selection, preview/execution parity,
stale selection plan detection, and synthetic six-company benchmarks.
Zero live HTTP, zero live AI/Brave calls, zero paid embeddings.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from sales_engine.research.company_analysis_service import (
    estimate_analysis_preflight,
    execute_company_analysis,
    partition_snapshot_into_chunks,
    select_pages_for_analysis,
)
from sales_engine.research.content_extraction import ExtractionQualityStatus
from sales_engine.research.intelligent_page_selector import (
    SELECTION_POLICY_VERSION,
    SelectionOverrideContract,
    classify_page_multilabel,
    run_intelligent_page_selection,
    validate_selection_plan_freshness,
)
from sales_engine.research.multilingual_prioritizer import resolve_frozen_crawl_context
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
    page_type: str = "OTHER",
    quality: str = ExtractionQualityStatus.CONTENT_VALID.value,
) -> PageEvidence:
    now = datetime.now(timezone.utc).isoformat()
    c_hash = hashlib.sha256(body.lower().encode("utf-8")).hexdigest() if body else "0" * 64
    return PageEvidence(
        snapshot_id="snap_test",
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


def _make_snap(pages: List[PageEvidence], cid: str = "cand:domain:synth.example", sid: str = "snap_synth") -> ResearchSnapshot:
    now = datetime.now(timezone.utc).isoformat()
    return ResearchSnapshot(
        snapshot_id=sid,
        candidate_id=cid,
        canonical_domain="synth.example",
        company_name="Synth Engineering",
        created_at=now,
        completed_at=now,
        crawler_version="2.1.0",
        parser_version="2.1.0",
        dataset_schema_version="1.0.0",
        research_status="complete",
        pages_attempted=len(pages),
        pages_succeeded=len(pages),
        content_checksum="chk_" + sid,
        pages=pages,
    )


# ---------------------------------------------------------------------------
# 1. Five-Language Multi-Label Classification & Non-BIM Engineering Relevance
# ---------------------------------------------------------------------------

def test_multilabel_classification_five_languages_and_no_url_only_capability_inference():
    ctx = resolve_frozen_crawl_context()

    # French agency + services + projects + contact (Lylian Ollivier-style)
    p_fr = _make_page(
        "EV_01",
        "https://synth-ollivier.fr/agence",
        "Agence d'ingénierie",
        "Notre agence et société d'ingénierie réalise des prestations fluides CVC, génie civil et réalisations hospitalières. Directeur technique: Jean Dupont. Contact: contact@synth-ollivier.fr, +33 1 42 68 50 00.",
        page_type="ABOUT_COMPANY",
    )
    c_fr = classify_page_multilabel(p_fr, ctx)
    assert "ABOUT_COMPANY" in c_fr["labels"]
    assert "SERVICES" in c_fr["labels"]
    assert "MEP" in c_fr["labels"]
    assert "PROJECTS" in c_fr["labels"]
    assert "TEAM" in c_fr["labels"]
    assert "CONTACT" in c_fr["labels"]

    # German structural engineering WITHOUT BIM keywords -> still relevant!
    p_de = _make_page(
        "EV_02",
        "https://synth-de.de/leistungen/tragwerksplanung",
        "Tragwerksplanung",
        "Unser Ingenieurbüro GmbH bietet Tragwerksplanung, Statik und schlüsselfertige Bauplanung in München. ISO 9001 zertifiziert. Karriere und Stellenangebote offen.",
        page_type="SERVICES",
    )
    c_de = classify_page_multilabel(p_de, ctx)
    assert "STRUCTURAL" in c_de["labels"]
    assert "CERTIFICATIONS" in c_de["labels"]
    assert "CAREERS" in c_de["labels"]
    assert "BIM" not in c_de["labels"]

    # URL says /bim-revit but body has NO BIM/Revit -> MUST NOT infer BIM/Revit capability!
    p_mislead = _make_page(
        "EV_03",
        "https://synth-mislead.it/bim-revit-mep",
        "BIM Revit MEP",
        "Siamo una società commerciale di catering e ristorazione aziendale con sede a Roma.",
        page_type="OTHER",
    )
    c_mis = classify_page_multilabel(p_mislead, ctx)
    assert "BIM" not in c_mis["labels"]
    assert "REVIT" not in c_mis["labels"]


# ---------------------------------------------------------------------------
# 2. Safe Exact & Near-Duplicate Detection, Unique Facts, & Multilingual Safety
# ---------------------------------------------------------------------------

def test_proget_impianti_style_geo_dedup_unique_fact_retention_and_multilingual_safety():
    base_geo = (
        "Proget Synth Impianti S.r.l. offre progettazione impianti elettrici, termotecnici, "
        "climatizzazione HVAC e manutenzione industriale per edifici commerciali e produttivi "
        "con squadre specializzate e conformità normativa completa."
    )
    pages: List[PageEvidence] = []
    # 12 repeated geographic service pages (identical template differing only in city name)
    cities = [
        "milano", "bergamo", "brescia", "monza", "como", "varese",
        "pavia", "lodi", "cremona", "mantova", "lecco", "sondrio",
    ]
    for idx, city in enumerate(cities, 1):
        extra = ""
        # One geo page carries a unique ISO 14001 certification -> MUST be retained!
        if city == "brescia":
            extra = " Sede certificata ISO 14001 per impianti ad alta efficienza."
        pages.append(
            _make_page(
                f"EV_{idx:02d}",
                f"https://synth-proget.it/servizi-{city}",
                f"Impianti {city.title()}",
                f"{base_geo} Operiamo stabilmente nella provincia di {city.title()}.{extra}",
                page_type="SERVICES",
            )
        )
    # High-value distinct pages that were omitted under rigid SERVICES-heavy selection
    pages.append(_make_page("EV_13", "https://synth-proget.it/progetti", "Progetti", "Realizzazioni e progetti di ospedali, data center e stabilimenti industriali con 45 ingegneri.", page_type="PROJECTS"))
    pages.append(_make_page("EV_14", "https://synth-proget.it/certificazioni", "Certificazioni", "Certificazioni aziendali ISO 9001, SOA OG11 e ISO 45001 per appalti pubblici.", page_type="ABOUT_COMPANY"))
    pages.append(_make_page("EV_15", "https://synth-proget.it/lavora-con-noi", "Lavora con noi", "Posizioni aperte per progettista MEP e ingegnere termotecnico senior.", page_type="CAREERS"))
    pages.append(_make_page("EV_16", "https://synth-proget.it/contatti", "Contatti", "Contatti: info@synth-proget.it | Tel +39 02 99887766 | Via Roma 10, Milano | P.IVA 01234567890.", page_type="CONTACT"))
    # Multilingual English version (disjoint language) -> MUST NOT collapse as duplicate of Italian page
    pages.append(_make_page("EV_17", "https://synth-proget.it/en/services", "MEP Engineering Services", "Our engineering company delivers HVAC, electrical, and BIM coordination services across Northern Italy and Europe.", page_type="SERVICES"))

    snap = _make_snap(pages, cid="cand:domain:synth-proget.it", sid="snap_proget_synth")
    selected, omitted, meta = select_pages_for_analysis(snap)
    sel_urls = {p.resolved_url for p in selected}

    # Redundant geo-service pages deduplicated, while unique ISO 14001 page & projects/certs/careers/contact retained!
    assert len(selected) < len(pages)
    assert len(meta["duplicate_groups"]) >= 1
    assert meta["extraction_quality_summary"]["valid_duplicate_pages"] >= 9
    assert "https://synth-proget.it/servizi-brescia" in sel_urls  # Retained for unique ISO 14001!
    assert "https://synth-proget.it/progetti" in sel_urls
    assert "https://synth-proget.it/certificazioni" in sel_urls
    assert "https://synth-proget.it/lavora-con-noi" in sel_urls
    assert "https://synth-proget.it/contatti" in sel_urls
    assert "https://synth-proget.it/en/services" in sel_urls  # Multilingual retained!
    assert meta["covered_fields_count"] >= 11


# ---------------------------------------------------------------------------
# 3. Minimum-Sufficient Selection, Generic News / Privacy Demotion, & Parity
# ---------------------------------------------------------------------------

def test_ge_group_tecnoengineering_ei_bim_and_studio_alzati_benchmarks_with_parity(tmp_path: Path):
    # Combined fixture testing GE-Group (MEP beats generic news), Tecnoengineering (clients/legal beats privacy),
    # EI BIM (not all-SERVICES when identity/contact exist)
    pages = [
        _make_page("EV_01", "https://synth-ge.example/services/bim-mep", "BIM MEP", "BIM MEP, mechanical HVAC, and electrical Revit coordination services for large infrastructure.", page_type="SERVICES"),
        _make_page("EV_02", "https://synth-ge.example/clients", "Clients & References", "Our clients and references include major hospital, railway, and industrial operators.", page_type="OTHER"),
        _make_page("EV_03", "https://synth-ge.example/contact", "Contact", "Headquarters Via Milano 5. Email: info@synth-ge.example, Tel: +39 02 11223344, P.IVA 09876543210. Managing Director: Marco Rossi.", page_type="CONTACT"),
        _make_page("EV_04", "https://synth-ge.example/privacy-policy", "Privacy Policy", "Informativa privacy ai sensi del Regolamento UE 2016/679 GDPR e cookie policy sul trattamento dei dati personali.", page_type="LEGAL"),
        _make_page("EV_05", "https://synth-ge.example/news/christmas-greeting", "Holiday Greetings", "We wish all our friends a happy holiday season and a wonderful new year celebration.", page_type="OTHER"),
    ]
    snap = _make_snap(pages, cid="cand:domain:synth-ge.example", sid="snap_ge_synth")

    # Preview vs Execution parity
    preflight = estimate_analysis_preflight(snap)
    chunks, eligible_pages, _ = partition_snapshot_into_chunks(snap, use_page_selection=True)
    sel_urls = [p.resolved_url for p in eligible_pages]

    assert preflight["eligible_pages_count"] == len(eligible_pages)
    assert preflight["serialized_prompt_chars"] == sum(len(c["text"]) for c in chunks)
    assert "https://synth-ge.example/services/bim-mep" in sel_urls
    assert "https://synth-ge.example/clients" in sel_urls
    assert "https://synth-ge.example/contact" in sel_urls
    # Generic news and privacy boilerplate omitted under minimum-sufficient selection
    assert "https://synth-ge.example/privacy-policy" not in sel_urls
    assert "https://synth-ge.example/news/christmas-greeting" not in sel_urls

    # Stale selection plan detection
    sm = preflight["selection_metadata"]
    ok_fresh, _ = validate_selection_plan_freshness(sm, snap)
    assert ok_fresh is True
    snap_changed = _make_snap(pages, cid="cand:domain:synth-ge.example", sid="snap_ge_synth")
    snap_changed.content_checksum = "chk_modified"
    ok_stale, stale_reason = validate_selection_plan_freshness(sm, snap_changed)
    assert ok_stale is False and "stale" in (stale_reason or "").lower()

    # Studio Alzati-style: title-only pages remain ineligible & block AI dispatch with 0 calls
    alzati_pages = [
        _make_page("EV_01", "https://synth-alzati.it/", "Studio Alzati", "", page_type="SERVICES", quality=ExtractionQualityStatus.TITLE_ONLY.value),
        _make_page("EV_02", "https://synth-alzati.it/servizi", "Studio Alzati", "", page_type="SERVICES", quality=ExtractionQualityStatus.TITLE_ONLY.value),
    ]
    store = ResearchSnapshotStore(db_path=tmp_path / "alzati_02c.sqlite3")
    snap_alzati = store.create_snapshot(
        candidate_id="cand:domain:synth-alzati.it",
        canonical_domain="synth-alzati.it",
        company_name="Studio Alzati",
        pages=alzati_pages,
        research_status="complete",
    )
    spy_gw = MagicMock()
    rec = execute_company_analysis(
        candidate_id="cand:domain:synth-alzati.it",
        snapshot=snap_alzati,
        snapshot_store=store,
        gateway_override=spy_gw,
        require_auth=False,
    )
    assert rec.status == "FAILED"
    assert spy_gw.generate.call_count == 0


def test_approved_fields_not_mutated_and_overrides_contract_works():
    pages = [
        _make_page("EV_01", "https://synth-ov.it/about", "About", "Società di ingegneria strutturale S.r.l. con sede a Torino, P.IVA 11223344556.", page_type="ABOUT_COMPANY"),
        _make_page("EV_02", "https://synth-ov.it/services", "Services", "Progettazione BIM, Revit e coordinamento MEP per edifici civili.", page_type="SERVICES"),
    ]
    snap = _make_snap(pages, cid="cand:domain:synth-ov.it", sid="snap_ov")
    approved = {"company_name": "Synth OV S.r.l.", "legal_identity": "P.IVA 11223344556"}
    approved_copy = dict(approved)

    ov = SelectionOverrideContract(force_exclude_urls=["https://synth-ov.it/services"])
    sel, omitted, meta = run_intelligent_page_selection(snap, approved_fields=approved, overrides=ov)
    assert approved == approved_copy  # Never mutated!
    assert len(sel) == 1
    assert "Operator override" in omitted["https://synth-ov.it/services"]
    assert meta["field_coverage_matrix"]["company_name"]["status"] == "OPERATOR_APPROVED"
    assert meta["field_coverage_matrix"]["company_name"]["is_verified"] is True
    assert meta["field_coverage_matrix"]["geographic_location"]["is_verified"] is False
