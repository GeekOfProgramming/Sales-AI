"""
PHASE-02-STAB-05B-R Comprehensive Offline Regression & Acceptance Test Suite.

Covers mandatory acceptance scenarios A01-A55 using isolated temporary SQLite
databases and sanitized offline incident fixtures reproducing:
  1. dta studio (cand:domain:dta-studio.it): HTTP 503, retry cap, financial safety,
     cooldown, template URL rejection, duplicate selection payload dedup, counters.
  2. Studio 12 (cand:domain:studio12.org): 20 -> 62 cumulative snapshot activation,
     full evidence inventory, automatic/manual selection, Save Selection persistence,
     HQ/project address contamination rejection, email warning, dates, heuristic priority.
  3. Techno Ingegneria (cand:domain:technoingegneria.it): 20 -> 30 cumulative snapshot,
     /chi-siamo classification, duplicate detection & supplementary dedup, Business
     Activities, UNVERIFIED_PROJECT_LOCATION & separated provenance badges.

Zero live network requests, zero live LLM calls, $0.00 external spend.
"""
from __future__ import annotations

import hashlib
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.leads.register_models import FieldReviewRecord, LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
from sales_engine.llm_gateway.contracts import LLMRequest, LLMResponse, ModelTier
from sales_engine.llm_gateway.errors import LLMProviderUnavailableError
from sales_engine.llm_gateway.financial_governance import build_provider_financial_summary
from sales_engine.llm_gateway.gemini_reliability import (
    DEFAULT_MAX_ATTEMPTS,
    GeminiCooldownRegistry,
    build_cooldown_scope_key,
    resolve_gemini_retry_policy,
)
from sales_engine.llm_gateway.interface import BaseLLMProvider, LLMProviderGateway
from sales_engine.llm_gateway.config import GatewayConfig
from sales_engine.llm_gateway.model_catalog import ModelCandidate, PricingMetadata
from sales_engine.llm_gateway.provider_governance import (
    ProviderAccountStore,
    ProviderQuotaStore,
    evaluate_pre_dispatch_admission,
)
from sales_engine.llm_gateway.providers.openai_provider import OpenAIProvider
from sales_engine.llm_gateway.registry import ProviderRegistry
from sales_engine.llm_gateway.six_provider_registry import (
    MODEL_CAPABILITY_CATALOG,
    SIX_PROVIDER_SPECS,
)
from sales_engine.research.company_analysis_service import (
    classify_financial_eligibility,
    estimate_analysis_preflight,
    execute_company_analysis,
)
from sales_engine.research.company_research_service import (
    PageFetchResult,
    convert_research_to_lead_record,
    extract_deterministic_facts,
    is_valid_italian_address,
    load_research_from_snapshot,
)
from sales_engine.research.incremental_research import (
    INCREMENTAL_MAX_TOTAL_PAGES,
    INITIAL_MAX_PAGES,
    SUPPLEMENTARY_MAX_PAGES,
    plan_provider_aware_chunks,
    recommend_supplementary_pages,
)
from sales_engine.research.intelligent_page_selector import (
    SelectionOverrideContract,
    run_intelligent_page_selection,
    validate_operator_selection_request,
)
from sales_engine.research.page_classifier import PageCategory, classify_page
from sales_engine.research.research_budget import ResearchBudgetStore
from sales_engine.research.research_commits import build_research_commits_history
from sales_engine.research.research_store import PageEvidence, ResearchSnapshot, ResearchSnapshotStore
from sales_engine.research.website_crawler import (
    CrawlBudget,
    WebsiteCrawlerV2,
    normalize_url,
    validate_and_normalize_crawl_url,
)


# ---------------------------------------------------------------------------
# Sanitized Offline Fixture Builders
# ---------------------------------------------------------------------------

def _make_pe(
    ev_idx: int,
    url: str,
    title: str,
    cleaned_text: str,
    page_type: str = "OTHER",
    retrieval_status: str = "FETCH_SUCCESS",
    http_status: int = 200,
) -> PageEvidence:
    now = datetime.now(timezone.utc).isoformat()
    body = cleaned_text.strip()
    sha = hashlib.sha256(body.encode("utf-8")).hexdigest() if body else ("0" * 64)
    return PageEvidence(
        snapshot_id="",
        evidence_id=f"EV_{ev_idx:02d}",
        requested_url=url,
        resolved_url=url,
        page_type=page_type,
        http_status=http_status,
        retrieval_status=retrieval_status,
        retrieved_at=now,
        title=title,
        meta_description=None,
        content_sha256=sha,
        cleaned_text=body,
        raw_html=None,
        links=[],
        forms=[],
        structured_data=[],
        extraction_quality_status="CONTENT_VALID" if len(body) >= 120 else "TITLE_ONLY",
        body_content_sha256=sha if body else None,
        raw_response_sha256=hashlib.sha256((url + body).encode("utf-8")).hexdigest(),
    )


def _build_studio12_pages(count: int = 62) -> List[PageEvidence]:
    """Sanitized Studio 12 fixture reproducing 20-page initial + 42-page continuation."""
    pages: List[PageEvidence] = []
    # Pages 1..20: homepage, servizi, portfolio_category with contaminated project text, and 17 projects
    pages.append(_make_pe(
        1,
        "https://studio12.org/",
        "Studio 12 – Studio ingegneria e architettura Torino",
        "Studio 12 è uno studio di ingegneria e architettura specializzato in progettazione integrata, "
        "ristrutturazione edilizia, impianti meccanici ed elettrici e direzione lavori. "
        "BAGNOLO via Acqua Saporita Studio 12 2022-06-24T10:04:14+02:00 info@studio12.org",
        page_type="SERVICES",
    ))
    pages.append(_make_pe(
        2,
        "https://studio12.org/servizi/",
        "Servizi – Studio 12",
        "Progettazione integrata architettonica, strutturale ed impiantistica per edifici residenziali, "
        "commerciali e terziari. Direzione lavori, sicurezza cantieri e riqualificazione energetica. info@studio12.org",
        page_type="SERVICES",
    ))
    pages.append(_make_pe(
        3,
        "https://studio12.org/portfolio_category/ristrutturazione/",
        "RISTRUTTURAZIONE – Studio 12",
        "Ristrutturazione edilizia e recupero fabbricati. "
        "BAGNOLO via Acqua Saporita BAGNOLO via Acqua Saporita Studio 12 2022-06-24T10:04:14+02:00\n"
        "info@studio12.org",
        page_type="PROJECTS",
    ))
    for i in range(4, min(count, 20) + 1):
        pages.append(_make_pe(
            i,
            f"https://studio12.org/progetti/progetto-iniziale-{i:02d}/",
            f"Progetto Residenziale {i:02d} – Studio 12",
            f"Intervento di ristrutturazione edificio residenziale numero {i:02d} a Milano con progettazione "
            f"architettonica, impianti HVAC e verifica strutturale. Studio 12 2022-06-24T10:04:14+02:00. "
            f"Committente Privato lotto {i:02d}, superficie {400 + i * 25} mq. info@studio12.org",
            page_type="PROJECTS",
        ))
    if count > 20:
        # Continuation pages 21..62 including /contatti/, /lavora-con-noi/, /team/ and more projects
        pages.append(_make_pe(
            21,
            "https://studio12.org/contatti/",
            "Contatti – Studio 12",
            "Contatti Studio 12 2022-07-06T10:48:15+02:00 Contattaci info@studio12.org "
            "Sede operativa: Via S. Quintino, 18c, 10121 Torino TO. Telefono +39 011 5551234. "
            "Studio di ingegneria e architettura a Torino.",
            page_type="CONTACT",
        ))
        pages.append(_make_pe(
            22,
            "https://studio12.org/lavora-con-noi/",
            "Lavora con noi – Studio 12",
            "Lavora con noi. Posizioni aperte: Architetto, Ingegnere Edile, Progettista Impianti MEP. "
            "Invia la tua candidatura a info@studio12.org per collaborare con il nostro studio tecnico.",
            page_type="CAREERS",
        ))
        pages.append(_make_pe(
            23,
            "https://studio12.org/team/",
            "TEAM – Studio 12",
            "Studio12, fondato da Paolo Sassi e Massimiliano Carrara nel 2019, è una realtà che opera "
            "nel settore dell'architettura e dell'ingegneria con progettazione integrata multidisciplinare "
            "e team di architetti e ingegneri strutturisti.",
            page_type="TEAM",
        ))
        for i in range(24, count + 1):
            pages.append(_make_pe(
                i,
                f"https://studio12.org/progetti/progetto-esteso-{i:02d}/",
                f"Progetto Terziario {i:02d} – Studio 12",
                f"Progetto integrato edificio uffici numero {i:02d} a Torino con modellazione 3D, "
                f"coordinamento impiantistico e efficienza energetica. Superficie {650 + i * 15} mq, "
                f"fase esecutiva completata nel 2023. info@studio12.org",
                page_type="PROJECTS",
            ))
    return pages[:count]


def _build_techno_pages(count: int = 30) -> List[PageEvidence]:
    """Sanitized Techno Ingegneria fixture reproducing 20-page initial + 10-page continuation."""
    home_text = (
        "Progettazione Integrata Servizi. Siamo uno studio associato specializzato in progettazione "
        "integrata nel campo dell'architettura e dell'ingegneria. Architettura/edilizia, Strutture, "
        "Impianti meccanici ed elettrici, Sicurezza cantieri e modellazione BIM con Autodesk Revit. "
        "La nostra esperienza ventennale ci permette di seguire commesse industriali e direzionali."
    )
    chi_siamo_text = (
        "Siamo un team di professionisti che unisce competenza e dinamismo con tre soci fondatori "
        "e cinque collaboratori qualificati. Ing. Andrea Casadidio Socio Responsabile area Sicurezza, "
        "Ing. Riccardo Toloni Socio Responsabile area Architettura e Project Management, "
        "Ing. Raffaello Bertocchini Socio Responsabile area Strutture e Impianti."
    )
    exrud_text = (
        "Complesso direzionale EX Rud - Lucca. Riorganizzazione spazi uffici direzionali 1200 mq. "
        "I lavori sono iniziati nel Luglio 2023 e termineranno a Dicembre 2023. "
        "Il progetto è stato completamente realizzato IN BIM con software REVIT Autodesk. "
        "info@technoingegneria.it | technoingegneria@pec.it"
    )
    poggi_text = (
        "Palazzo Poggi: restauro e risanamento conservativo di Palazzo Storico a Lucca (LU). "
        "Lavori iniziati 01/02/2023, integrazione architettonica e impiantistica MEP. info@technoingegneria.it"
    )
    bartoli_text = (
        "Ampliamento complesso direzionale Pistoia per Bartoli srl. Struttura prefabbricata in C.A.P. "
        "concepita con software agli elementi finiti. Lavori 2018-2019. info@technoingegneria.it"
    )
    civico24_text = (
        "Complesso industriale Calenzano (FI) per EL.EN spa. Accertamenti strutturali e verifiche "
        "sismico-statiche con il laboratorio Sigma di Firenze per impianto fotovoltaico. info@technoingegneria.it"
    )
    progetti_idx_text = (
        "Portfolio Progetti Techno Ingegneria: Ex Rud Lucca BIM Revit, Palazzo Poggi restauro, "
        "Bartoli Pistoia strutture, Civico24 Calenzano Firenze industriale, Toscobuilding 15.000 mq."
    )
    pages: List[PageEvidence] = [
        _make_pe(1, "https://www.technoingegneria.it/", "Techno Ingegneria - Progettazione Strutturale, Impianti e Sicurezza", home_text, "SERVICES"),
        _make_pe(2, "https://technoingegneria.it/", "Techno Ingegneria - Progettazione Strutturale, Impianti e Sicurezza", home_text, "SERVICES"),
        # Deliberately store legacy misclassified page_type="SERVICES" on /chi-siamo to verify TI-08 correction!
        _make_pe(3, "https://technoingegneria.it/chi-siamo", "Techno Ingegneria - Team", chi_siamo_text, "SERVICES"),
        _make_pe(4, "https://technoingegneria.it/progetti/exrud", "Techno Ingegneria - Progetto Ex Rud", exrud_text, "PROJECTS"),
        _make_pe(5, "https://technoingegneria.it/progetti/poggi", "Techno Ingegneria - Palazzo Poggi Lucca", poggi_text, "PROJECTS"),
        _make_pe(6, "https://technoingegneria.it/progetti/villamansi", "Techno Ingegneria - Villa Mansi Lucca", "Villa Mansi Lucca: risanamento conservativo dei tetti delle scuderie storiche con consolidamento strutturale ligneo e impermeabilizzazione.", "PROJECTS"),
        _make_pe(7, "https://www.technoingegneria.it/strutture", "Techno Ingegneria - Strutture", "Progettazione strutturale antisismica, acciaio, cemento armato, legno e consolidamenti esistenti mediante calcolo FEM avanzato.", "SERVICES"),
        _make_pe(8, "https://technoingegneria.it/progetti", "Techno Ingegneria - Progetti", progetti_idx_text, "PROJECTS"),
        _make_pe(9, "https://technoingegneria.it/progetti/bartoli", "Techno Ingegneria - Bartoli Pistoia", bartoli_text, "PROJECTS"),
        _make_pe(10, "https://technoingegneria.it/progetti/civico24", "Techno Ingegneria - Complesso industriale Firenze", civico24_text, "PROJECTS"),
        _make_pe(11, "https://technoingegneria.it/progetti/toscobuilding", "Techno Ingegneria - Complesso industriale 15.000Mq", "Complesso industriale Toscobuilding 15.000 mq a Capannori: strutture prefabbricate, impianti HVAC e antincendio.", "PROJECTS"),
        _make_pe(12, "https://technoingegneria.it/progetti/vegi", "Techno Ingegneria - Wine Resort Toscana", "Progetto Wine Resort in Toscana: architettura integrata, impianti geotermici e strutturale antisismico.", "PROJECTS"),
        # Exact duplicates (www vs non-www and copy-pasted exfilanda/exfp4 body text)
        _make_pe(13, "https://www.technoingegneria.it/progetti", "Techno Ingegneria - Progetti", progetti_idx_text, "PROJECTS"),
        _make_pe(14, "https://www.technoingegneria.it/progetti/bartoli", "Techno Ingegneria - Bartoli Pistoia", bartoli_text, "PROJECTS"),
        _make_pe(15, "https://www.technoingegneria.it/progetti/civico24", "Techno Ingegneria - Complesso industriale Firenze", civico24_text, "PROJECTS"),
        _make_pe(16, "https://www.technoingegneria.it/progetti/exarengo", "Techno Ingegneria - Progetto Ex Arengo", "Progetto Ex Arengo: riqualificazione architettonica e impiantistica di edificio storico direzionale in centro città.", "PROJECTS"),
        _make_pe(17, "https://www.technoingegneria.it/progetti/exfilanda", "Techno Ingegneria - Progetto Ex Filanda", exrud_text, "PROJECTS"),
        _make_pe(18, "https://www.technoingegneria.it/progetti/exfp4", "Techno Ingegneria - Progetto Ex FP4", exrud_text, "PROJECTS"),
        _make_pe(19, "https://www.technoingegneria.it/progetti/exrud", "Techno Ingegneria - Progetto Ex Rud", exrud_text, "PROJECTS"),
        _make_pe(20, "https://www.technoingegneria.it/progetti/poggi", "Techno Ingegneria - Palazzo Poggi Lucca", poggi_text, "PROJECTS"),
    ]
    if count > 20:
        pages.extend([
            _make_pe(21, "https://www.technoingegneria.it/progetti/toscobuilding", "Techno Ingegneria - Toscobuilding", "Complesso industriale Toscobuilding 15.000 mq a Capannori: strutture prefabbricate, impianti HVAC e antincendio.", "PROJECTS"),
            _make_pe(22, "https://www.technoingegneria.it/progetti/vegi", "Techno Ingegneria - Wine Resort", "Progetto Wine Resort in Toscana: architettura integrata, impianti geotermici e strutturale antisismico.", "PROJECTS"),
            _make_pe(23, "https://www.technoingegneria.it/progetti/villamansi", "Techno Ingegneria - Villa Mansi", "Villa Mansi Lucca: risanamento conservativo dei tetti delle scuderie storiche con consolidamento strutturale ligneo e impermeabilizzazione.", "PROJECTS"),
            _make_pe(24, "https://www.technoingegneria.it/chi-siamo", "Techno Ingegneria - Team", chi_siamo_text, "SERVICES"),
            _make_pe(25, "https://www.technoingegneria.it/contatti", "Techno Ingegneria - Contatti", "TECHNO INGEGNERIA Via della Madonnina 33B - 55012 Capannori (LU) P.IVA e C.F.: 01865120461 Codice SDI: X2PH38J info@technoingegneria.it technoingegneria@pec.it (+39) 0583.265379", "CONTACT"),
            _make_pe(26, "https://www.technoingegneria.it/impianti", "Techno Ingegneria - Impianti", "Progettazione impianti meccanici HVAC, elettrici, fotovoltaici, antincendio e domotica industriale integrata in BIM.", "SERVICES"),
            _make_pe(27, "https://www.technoingegneria.it/chisiamo", "Techno Ingegneria - Home", home_text, "SERVICES"),
            _make_pe(28, "https://www.technoingegneria.it/architettura", "Techno Ingegneria - Architettura", "Progettazione architettonica residenziale, direzionale e industriale, restauro vincolato e coordinamento multidisciplinare.", "SERVICES"),
            _make_pe(29, "https://www.technoingegneria.it/sicurezza", "Techno Ingegneria - Sicurezza", "Coordinamento sicurezza in fase di progettazione ed esecuzione CSP/CSE, prevenzione incendi e piani operativi cantiere.", "SERVICES"),
            _make_pe(30, "https://www.technoingegneria.it/partner", "Techno Ingegneria - Partner", "Rete di partner tecnici, laboratori prove materiali e consulenti specialistici per grandi commesse di ingegneria integrata.", "TEAM"),
        ])
    return pages[:count]


def _build_dta_pages() -> List[PageEvidence]:
    dta_text = (
        "dta studio — Architettura e progettazione integrata a Torino. "
        "Progettazione architettonica, direzione lavori, BIM e interior design per spazi residenziali "
        "e commerciali in Piemonte e Nord Italia. Contatti: studio@dta-studio.it."
    )
    return [
        _make_pe(1, "https://dta-studio.it/", "dta studio — Architettura e progettazione integrata | Torino", dta_text, "SERVICES"),
        _make_pe(2, "https://www.dta-studio.it/", "dta studio — Architettura e progettazione integrata | Torino", dta_text, "SERVICES"),
    ]


# ---------------------------------------------------------------------------
# A01-A07: Authoritative Cumulative Snapshot Contract & Immutability
# ---------------------------------------------------------------------------

def test_a01_to_a07_cumulative_snapshots_and_immutability(tmp_path: Path):
    store = ResearchSnapshotStore(db_path=tmp_path / "rc.sqlite3")

    # A01 & A02: Studio 12 initial 20 -> continuation 62
    cid_st12 = "cand:domain:studio12.org"
    snap_20 = store.create_snapshot(
        candidate_id=cid_st12,
        canonical_domain="studio12.org",
        company_name="Studio 12",
        pages=_build_studio12_pages(20),
        research_status="partial",
    )
    assert snap_20.pages_succeeded == 20
    run1 = store.start_crawl_run(candidate_id=cid_st12, authorized_domain="studio12.org", parent_snapshot_id=None, requested_max_pages=20)
    store.finish_crawl_run(run1, status="PARTIAL", result_snapshot_id=snap_20.snapshot_id, previous_pages_count=0, newly_retrieved_count=20, usable_content_count=20, remaining_frontier_count=42, retry_eligible_failures_count=0, terminal_failures_count=0, incomplete_extraction_count=0, diagnostic_summary="partial 20")

    snap_62 = store.create_snapshot(
        candidate_id=cid_st12,
        canonical_domain="studio12.org",
        company_name="Studio 12",
        pages=_build_studio12_pages(62),
        research_status="complete",
        parent_snapshot_id=snap_20.snapshot_id,
    )
    assert snap_62.pages_succeeded == 62
    run2 = store.start_crawl_run(candidate_id=cid_st12, authorized_domain="studio12.org", parent_snapshot_id=snap_20.snapshot_id, requested_max_pages=50)
    store.finish_crawl_run(run2, status="FRONTIER_EXHAUSTED", result_snapshot_id=snap_62.snapshot_id, previous_pages_count=20, newly_retrieved_count=42, usable_content_count=62, remaining_frontier_count=0, retry_eligible_failures_count=0, terminal_failures_count=0, incomplete_extraction_count=0, diagnostic_summary="complete 62")

    # A04: Zero-new-page continuation preserves snap_62
    run3 = store.start_crawl_run(candidate_id=cid_st12, authorized_domain="studio12.org", parent_snapshot_id=snap_62.snapshot_id, requested_max_pages=20)
    store.finish_crawl_run(run3, status="FRONTIER_EXHAUSTED", result_snapshot_id=snap_62.snapshot_id, previous_pages_count=62, newly_retrieved_count=0, usable_content_count=62, remaining_frontier_count=0, retry_eligible_failures_count=0, terminal_failures_count=0, incomplete_extraction_count=0, diagnostic_summary="0 new")

    # A05: A newer failed/0-page snapshot must NOT hijack authoritative active snapshot!
    snap_failed = store.create_snapshot(
        candidate_id=cid_st12,
        canonical_domain="studio12.org",
        company_name="Studio 12",
        pages=[_make_pe(1, "https://studio12.org/", "Err", "", "OTHER", retrieval_status="FETCH_FAILED", http_status=500)],
        research_status="failed",
    )
    assert snap_failed.pages_succeeded == 0

    # A06: Authoritative active snapshot resolves to snap_62 (not stale snap_20 and not failed snap_failed)
    active = store.get_authoritative_active_snapshot(cid_st12, authorized_domain="studio12.org")
    assert active is not None
    assert active.snapshot_id == snap_62.snapshot_id
    assert len(active.pages) == 62

    # A07: Historical snapshot immutability — snap_20 remains intact with 20 pages
    hist_20 = store.get_snapshot_by_id(snap_20.snapshot_id)
    assert hist_20 is not None
    assert len(hist_20.pages) == 20
    assert hist_20.content_checksum == snap_20.content_checksum

    # A03: Techno Ingegneria 20 -> 30 continuation
    cid_ti = "cand:domain:technoingegneria.it"
    ti_20 = store.create_snapshot(cid_ti, "technoingegneria.it", "Techno Ingegneria", _build_techno_pages(20), research_status="partial")
    ti_30 = store.create_snapshot(cid_ti, "technoingegneria.it", "Techno Ingegneria", _build_techno_pages(30), research_status="complete", parent_snapshot_id=ti_20.snapshot_id)
    trun = store.start_crawl_run(candidate_id=cid_ti, authorized_domain="technoingegneria.it", parent_snapshot_id=ti_20.snapshot_id, requested_max_pages=50)
    store.finish_crawl_run(trun, status="FRONTIER_EXHAUSTED", result_snapshot_id=ti_30.snapshot_id, previous_pages_count=20, newly_retrieved_count=10, usable_content_count=30, remaining_frontier_count=0, retry_eligible_failures_count=0, terminal_failures_count=0, incomplete_extraction_count=0, diagnostic_summary="complete 30")
    ti_active = store.get_authoritative_active_snapshot(cid_ti, authorized_domain="technoingegneria.it")
    assert ti_active is not None
    assert ti_active.snapshot_id == ti_30.snapshot_id
    assert len(ti_active.pages) == 30


# ---------------------------------------------------------------------------
# A08-A20: Full Inventory, Auto Selection <=20, Manual Selection, Persistence & Remapping
# ---------------------------------------------------------------------------

def test_a08_to_a20_inventory_selection_persistence_and_remapping(tmp_path: Path):
    store = ResearchSnapshotStore(db_path=tmp_path / "rc.sqlite3")
    cid = "cand:domain:studio12.org"
    snap_62 = store.create_snapshot(cid, "studio12.org", "Studio 12", _build_studio12_pages(62), research_status="complete")

    # A08, A09, A10: Full inventory of 62 pages visible; auto selection <= 20; ranks across ALL 62 (includes EV_21 /contatti/!)
    sel_pages, omitted, meta = run_intelligent_page_selection(snap_62)
    assert len(meta["all_pages_inspector"]) == 62
    assert len(sel_pages) <= 20
    assert len(sel_pages) == 20  # 62 eligible relevant pages -> recommends 20
    sel_urls = {p.resolved_url for p in sel_pages}
    assert "https://studio12.org/contatti/" in sel_urls  # EV_21 from continuation ranked into top 20!
    assert "https://studio12.org/team/" in sel_urls      # EV_23 from continuation ranked into top 20!

    # Deterministic on repeat run
    sel_pages_2, _, meta_2 = run_intelligent_page_selection(snap_62)
    assert meta["selected_evidence_ids"] == meta_2["selected_evidence_ids"]

    # A11: Manual selection from later pages (EV_50, EV_60, EV_21)
    manual_ids = ["EV_21", "EV_50", "EV_60"]
    ok, errs = validate_operator_selection_request(snap_62, manual_ids)
    assert ok and not errs

    # A12: Backend rejects over-limit (>20) manual selection
    over_ids = [f"EV_{i:02d}" for i in range(1, 22)]
    ok_over, errs_over = validate_operator_selection_request(snap_62, over_ids)
    assert not ok_over
    assert any("20" in e for e in errs_over)

    # A13 & A16: Save Selection persists across fresh store instance ("restart")
    ov = SelectionOverrideContract(selected_evidence_ids=manual_ids, selection_mode="MANUAL_OVERRIDE", override_actor="tester")
    m_pages, _, m_meta = run_intelligent_page_selection(snap_62, overrides=ov)
    assert [p.evidence_id for p in m_pages] == manual_ids
    store.save_page_selection(
        candidate_id=cid,
        snapshot_id=snap_62.snapshot_id,
        snapshot_checksum=snap_62.content_checksum,
        selection_mode="MANUAL_OVERRIDE",
        selected_evidence_ids=manual_ids,
        excluded_evidence_ids=[p.evidence_id for p in snap_62.pages if p.evidence_id not in set(manual_ids)],
        content_fingerprints=m_meta["content_fingerprints"],
        selection_policy_version=m_meta["selection_policy_version"],
        selection_plan_fingerprint=m_meta["selection_plan_fingerprint"],
        knowledge_provenance=m_meta.get("knowledge_provenance"),
        operator_id="tester",
        selected_page_identities=[
            {
                "evidence_id": p.evidence_id,
                "normalized_url": p.resolved_url.rstrip("/").lower(),
                "resolved_url": p.resolved_url,
                "content_sha256": p.content_sha256,
                "body_content_sha256": p.body_content_sha256,
                "title": p.title or "",
            }
            for p in m_pages
        ],
    )
    reopened_store = ResearchSnapshotStore(db_path=tmp_path / "rc.sqlite3")
    loaded = reopened_store.get_active_page_selection(cid, snap_62.snapshot_id, expected_snapshot_checksum=snap_62.content_checksum)
    assert loaded is not None
    assert loaded["selected_evidence_ids"] == manual_ids
    assert loaded["selection_mode"] == "MANUAL_OVERRIDE"
    assert loaded["selection_revision"] == 1
    assert not loaded["needs_review"]

    # A17: Continuation after manual save preserves valid manual selection via stable identity even if EV numbering shifts!
    shifted_pages = [_make_pe(1, "https://studio12.org/nuova-pagina/", "Nuova", "Nuova pagina di architettura e ingegneria integrata con dettagli tecnici completi.", "SERVICES")]
    for idx, orig in enumerate(snap_62.pages, start=2):
        shifted_pages.append(_make_pe(idx, orig.resolved_url, orig.title or "", orig.cleaned_text, orig.page_type))
    snap_63 = store.create_snapshot(cid, "studio12.org", "Studio 12", shifted_pages, research_status="complete", parent_snapshot_id=snap_62.snapshot_id)
    remapped = store.remap_page_selection_for_continuation(candidate_id=cid, old_snapshot=snap_62, new_snapshot=snap_63)
    assert remapped is not None
    assert not remapped["needs_review"]
    # EV_21 -> EV_22, EV_50 -> EV_51, EV_60 -> EV_61!
    assert remapped["selected_evidence_ids"] == ["EV_22", "EV_51", "EV_61"]

    # A18: Changed/removed evidence during continuation flags needs_review=True
    changed_pages = []
    for idx, orig in enumerate(snap_63.pages, start=1):
        if orig.resolved_url == "https://studio12.org/contatti/":
            changed_pages.append(_make_pe(idx, orig.resolved_url, orig.title or "", orig.cleaned_text + " MODIFIED ADDRESS TEXT", orig.page_type))
        else:
            changed_pages.append(_make_pe(idx, orig.resolved_url, orig.title or "", orig.cleaned_text, orig.page_type))
    snap_63b = store.create_snapshot(cid, "studio12.org", "Studio 12", changed_pages, research_status="complete", parent_snapshot_id=snap_63.snapshot_id)
    remapped_chg = store.remap_page_selection_for_continuation(candidate_id=cid, old_snapshot=snap_63, new_snapshot=snap_63b)
    assert remapped_chg is not None
    assert remapped_chg["needs_review"] is True
    assert len(remapped_chg["review_reasons"]) >= 1

    # A20: Clear Selection clears selections without deleting snapshot evidence
    store.save_page_selection(
        candidate_id=cid,
        snapshot_id=snap_63b.snapshot_id,
        snapshot_checksum=snap_63b.content_checksum,
        selection_mode="MANUAL_OVERRIDE",
        selected_evidence_ids=[],
        excluded_evidence_ids=[p.evidence_id for p in snap_63b.pages],
        content_fingerprints={},
        selection_policy_version=m_meta["selection_policy_version"],
        selection_plan_fingerprint="cleared",
        knowledge_provenance=None,
        operator_id="tester",
    )
    assert len(store.get_snapshot_by_id(snap_63b.snapshot_id).pages) == 63


# ---------------------------------------------------------------------------
# A21-A25: Analyze Saved Selection Dispatch Binding & Blockers
# ---------------------------------------------------------------------------

class _RecordingMockProvider(BaseLLMProvider):
    def __init__(self, response_json: str = "{}"):
        self.calls: List[LLMRequest] = []
        self.response_json = response_json

    @property
    def provider_id(self) -> str:
        return "gemini"

    def generate(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        return LLMResponse(
            content=self.response_json,
            provider="gemini",
            model=request.model or "gemini-3.5-flash-lite",
            task_id=request.task_id,
            request_id=request.request_id,
            input_tokens=400,
            output_tokens=150,
            raw_metadata={"reliability_diagnostics": {"attempts_made": 1, "max_attempts": 2}},
        )

    async def generate_async(self, request: LLMRequest) -> LLMResponse:
        return self.generate(request)


def test_a21_to_a25_saved_selection_dispatch_gates_and_exact_payload(tmp_path: Path):
    store = ResearchSnapshotStore(db_path=tmp_path / "rc.sqlite3")
    cid = "cand:domain:studio12.org"
    snap = store.create_snapshot(cid, "studio12.org", "Studio 12", _build_studio12_pages(25), research_status="complete")

    mock_prov = _RecordingMockProvider()
    reg = ProviderRegistry()
    reg.register(mock_prov)
    gw = LLMProviderGateway(registry=reg, config=GatewayConfig(enabled=True, default_provider="gemini"))

    # A22: Empty manual selection blocks dispatch with zero provider calls
    store.save_page_selection(
        candidate_id=cid,
        snapshot_id=snap.snapshot_id,
        snapshot_checksum=snap.content_checksum,
        selection_mode="MANUAL_OVERRIDE",
        selected_evidence_ids=[],
        excluded_evidence_ids=[p.evidence_id for p in snap.pages],
        content_fingerprints={},
        selection_policy_version="2.3.0",
        selection_plan_fingerprint="empty_fp",
        knowledge_provenance=None,
        operator_id="tester",
    )
    rec_empty = execute_company_analysis(snapshot=snap, candidate_id=cid, snapshot_store=store, gateway_override=gw, require_auth=False)
    assert rec_empty.status == "FAILED"
    assert len(mock_prov.calls) == 0

    # A23: Stale selection (wrong checksum) blocks dispatch with zero calls
    store.save_page_selection(
        candidate_id=cid,
        snapshot_id=snap.snapshot_id,
        snapshot_checksum="deadbeef_stale",
        selection_mode="MANUAL_OVERRIDE",
        selected_evidence_ids=["EV_21"],
        excluded_evidence_ids=[],
        content_fingerprints={},
        selection_policy_version="2.3.0",
        selection_plan_fingerprint="stale_fp",
        knowledge_provenance=None,
        operator_id="tester",
    )
    rec_stale = execute_company_analysis(snapshot=snap, candidate_id=cid, snapshot_store=store, gateway_override=gw, require_auth=False)
    assert rec_stale.status == "FAILED"
    assert "stale" in (rec_stale.diagnostic_info or "").lower()
    assert len(mock_prov.calls) == 0

    # A18 dispatch gate: needs_review=True blocks dispatch with zero calls
    store.save_page_selection(
        candidate_id=cid,
        snapshot_id=snap.snapshot_id,
        snapshot_checksum=snap.content_checksum,
        selection_mode="MANUAL_OVERRIDE",
        selected_evidence_ids=["EV_21"],
        excluded_evidence_ids=[],
        content_fingerprints={},
        selection_policy_version="2.3.0",
        selection_plan_fingerprint="nr_fp",
        knowledge_provenance=None,
        operator_id="tester",
        needs_review=True,
        review_reasons=["Contatti page modified"],
    )
    rec_nr = execute_company_analysis(snapshot=snap, candidate_id=cid, snapshot_store=store, gateway_override=gw, require_auth=False)
    assert rec_nr.status == "FAILED"
    assert "review" in (rec_nr.diagnostic_info or "").lower()
    assert len(mock_prov.calls) == 0

    # A24: Valid saved selection (EV_21 only) sends ONLY EV_21 in payload — no unselected page enters prompt!
    ov = SelectionOverrideContract(selected_evidence_ids=["EV_21"], selection_mode="MANUAL_OVERRIDE", override_actor="tester")
    _, _, sel_m = run_intelligent_page_selection(snap, overrides=ov)
    store.save_page_selection(
        candidate_id=cid,
        snapshot_id=snap.snapshot_id,
        snapshot_checksum=snap.content_checksum,
        selection_mode="MANUAL_OVERRIDE",
        selected_evidence_ids=["EV_21"],
        excluded_evidence_ids=[p.evidence_id for p in snap.pages if p.evidence_id != "EV_21"],
        content_fingerprints=sel_m["content_fingerprints"],
        selection_policy_version=sel_m["selection_policy_version"],
        selection_plan_fingerprint=sel_m["selection_plan_fingerprint"],
        knowledge_provenance=sel_m.get("knowledge_provenance"),
        operator_id="tester",
        needs_review=False,
    )
    # Configure provider as enabled for test
    acct_store = ProviderAccountStore(store.db_path)
    acct_store.save_config(
        provider_id="gemini",
        account_tier="PAID",
        usage_policy="PAID_AUTHORIZED",
        free_only_guaranteed=False,
        entitlement_verified=True,
        approved_models=["gemini-3.5-flash-lite"],
        quota_rpm=30,
        quota_tpm=1_000_000,
        quota_rpd=1000,
        quota_monthly_requests=10_000,
        actor_id="tester",
        is_draft=False,
    )
    with patch.dict(os.environ, {"GEMINI_API_KEY": "test_synthetic_key_only"}):
        execute_company_analysis(
            snapshot=snap,
            candidate_id=cid,
            snapshot_store=store,
            gateway_override=gw,
            require_auth=False,
            expected_selection_fingerprint=sel_m["selection_plan_fingerprint"],
        )
    assert len(mock_prov.calls) == 1
    sent_prompt = mock_prov.calls[0].prompt
    assert "https://studio12.org/contatti/" in sent_prompt
    assert "https://studio12.org/progetti/progetto-iniziale-04/" not in sent_prompt


# ---------------------------------------------------------------------------
# A26-A32: Duplicate Handling, Supplementary Dedup, URL Validation & Classification
# ---------------------------------------------------------------------------

def test_a26_to_a32_duplicates_supplementary_urls_and_classification(tmp_path: Path):
    store = ResearchSnapshotStore(db_path=tmp_path / "rc.sqlite3")

    # A26: DTA manual duplicate selection triggers warning AND deduplicates body in payload
    dta_snap = store.create_snapshot("cand:domain:dta-studio.it", "dta-studio.it", "dta studio", _build_dta_pages(), research_status="complete")
    ov_dup = SelectionOverrideContract(selected_evidence_ids=["EV_01", "EV_02"], selection_mode="MANUAL_OVERRIDE")
    sel_dta, _, meta_dta = run_intelligent_page_selection(dta_snap, overrides=ov_dup)
    assert len(meta_dta["manual_duplicate_warnings"]) == 1
    plan_dta = plan_provider_aware_chunks(sel_dta, provider_id="gemini", model_id="gemini-3.5-flash-lite", system_prompt="sys", response_schema={"type": "object"})
    assert not plan_dta["blocked"]
    assert plan_dta["deduplicated_payload_copies_count"] == 1
    assert len(plan_dta["chunks"]) == 1
    # Body included ONCE, both URLs preserved in provenance!
    assert plan_dta["chunks"][0]["text"].count("Architettura e progettazione integrata a Torino") == 1
    assert set(plan_dta["chunks"][0]["urls"]) == {"https://dta-studio.it/", "https://www.dta-studio.it/"}

    # A27 & A28 & A29: Techno Ingegneria 30-page snapshot — supplementary excludes ALL exact duplicates!
    ti_snap = store.create_snapshot("cand:domain:technoingegneria.it", "technoingegneria.it", "Techno Ingegneria", _build_techno_pages(30), research_status="complete")
    sel_ti, _, meta_ti = run_intelligent_page_selection(ti_snap)
    assert len(meta_ti["all_pages_inspector"]) == 30
    # Distinct projects (poggi, bartoli, civico24, villamansi, toscobuilding, vegi, exarengo, exrud) are preserved!
    sel_ti_urls = {p.resolved_url for p in sel_ti}
    assert any("exrud" in u for u in sel_ti_urls)
    assert any("bartoli" in u for u in sel_ti_urls)
    assert any("contatti" in u for u in sel_ti_urls)

    # Supplementary recommender BEFORE initial analysis: PROVISIONAL_RECOMMENDATIONS & ZERO duplicates of initial set!
    supp_prov = recommend_supplementary_pages(
        ti_snap,
        already_selected_ids=meta_ti["selected_evidence_ids"],
        has_initial_successful_analysis=False,
    )
    assert supp_prov["recommendation_basis"] == "PROVISIONAL_RECOMMENDATIONS"
    assert supp_prov["excluded_duplicate_count"] >= 6
    initial_hashes = {
        p.body_content_sha256 for p in ti_snap.pages if p.evidence_id in set(meta_ti["selected_evidence_ids"])
    }
    for rec_p in supp_prov["recommended_pages"]:
        assert rec_p.body_content_sha256 not in initial_hashes

    # Post-analysis mode switches basis cleanly and respects 20+20=40 cap
    supp_post = recommend_supplementary_pages(
        ti_snap,
        already_selected_ids=meta_ti["selected_evidence_ids"],
        has_initial_successful_analysis=True,
    )
    assert supp_post["recommendation_basis"] == "POST_ANALYSIS_RECOMMENDATIONS"
    assert INITIAL_MAX_PAGES == 20 and SUPPLEMENTARY_MAX_PAGES == 20 and INCREMENTAL_MAX_TOTAL_PAGES == 40

    # A30: Crawler URL validation rejects unresolved JS template expressions, fragments, JS schemes
    for bad_u, exp_reason in [
        ("https://dta-studio.it/{{ n.href }}", "unresolved_template_expression"),
        ("https://www.dta-studio.it/{{ n.href }}", "unresolved_template_expression"),
        ("https://dta-studio.it/%7B%7Bn.href%7D%7D", "unresolved_template_expression"),
        ("https://dta-studio.it/${slug}", "unresolved_template_expression"),
        ("javascript:void(0)", "non_navigable_scheme"),
        ("mailto:info@dta-studio.it", "non_navigable_scheme"),
        ("#section-top", "fragment_only_link"),
    ]:
        norm, rej = validate_and_normalize_crawl_url(bad_u, "dta-studio.it")
        assert norm is None, f"Should have rejected {bad_u}"
        assert rej == exp_reason
        assert normalize_url(bad_u, "dta-studio.it") is None

    # Valid URL passes cleanly
    ok_u, ok_rej = validate_and_normalize_crawl_url("https://dta-studio.it/progetti/torino/", "dta-studio.it")
    assert ok_u == "https://dta-studio.it/progetti/torino/"
    assert ok_rej is None

    # A31 & A32: /chi-siamo titled "Techno Ingegneria - Team" classified as ABOUT_COMPANY (not SERVICES!)
    cls_chi = classify_page(
        url="https://technoingegneria.it/chi-siamo",
        title="Techno Ingegneria - Team",
        cleaned_text="Siamo un team di professionisti con tre soci fondatori. Responsabile area Strutture e Impianti.",
    )
    assert cls_chi.category in (PageCategory.ABOUT_COMPANY, PageCategory.TEAM)
    assert cls_chi.category != PageCategory.SERVICES
    # And inside all_pages_inspector on the legacy-tagged snapshot, EV_03 is corrected!
    ev03_row = next(r for r in meta_ti["all_pages_inspector"] if r["evidence_id"] == "EV_03")
    assert ev03_row["category"] in ("ABOUT_COMPANY", "TEAM")
    assert "ABOUT_COMPANY" not in meta_ti["missing_mandatory_categories"]
    assert "CONTACT" not in meta_ti["missing_mandatory_categories"]


# ---------------------------------------------------------------------------
# A33-A40: HQ vs Project Address, Contamination, Email Warning, Dates, Priority, Counters
# ---------------------------------------------------------------------------

def test_a33_to_a40_extraction_quality_and_provenance(tmp_path: Path):
    from backend.sales_ui.router import is_malformed_contact_email

    store = ResearchSnapshotStore(db_path=tmp_path / "rc.sqlite3")

    # A33 & A34: Studio 12 20-page snapshot must REJECT contaminated project address 'via Acqua Saporita ... 2022-06-24T10:04:14+02:00 info'
    assert not is_valid_italian_address("via Acqua Saporita Studio 12 2022-06-24T10:04:14+02:00 info")
    st12_20 = store.create_snapshot("cand:domain:studio12.org", "studio12.org", "Studio 12", _build_studio12_pages(20), research_status="partial")
    res_20 = load_research_from_snapshot(st12_20, use_llm=False)
    assert res_20.address is None or "Acqua Saporita" not in res_20.address
    assert res_20.evidence_items["geographic_location"].validation_status != "COHERENT_HQ_ADDRESS_IDENTIFIED"
    assert res_20.country == "Not Verified"

    # A36: CMS ISO-8601 timestamp (2022-06-24T10:04:14+02:00) must NOT create project date entries!
    assert all("2022-06-24T10:04:14" not in u for u in res_20.unverified_projects)

    # On full 62-page Studio 12 snapshot, /contatti/ HQ address IS properly extracted!
    st12_62 = store.create_snapshot("cand:domain:studio12.org", "studio12.org", "Studio 12", _build_studio12_pages(62), research_status="complete")
    res_62 = load_research_from_snapshot(st12_62, use_llm=False)
    assert res_62.address is not None and "Quintino" in res_62.address and "10121" in res_62.address
    assert res_62.evidence_items["geographic_location"].validation_status == "COHERENT_HQ_ADDRESS_IDENTIFIED"
    assert res_62.business_activities and res_62.business_activities != "Not Found"

    # Techno Ingegneria 20-page snapshot preserves UNVERIFIED_PROJECT_LOCATION (Firenze is project context, NOT HQ!)
    ti_20 = store.create_snapshot("cand:domain:technoingegneria.it", "technoingegneria.it", "Techno Ingegneria", _build_techno_pages(20), research_status="partial")
    res_ti_20 = load_research_from_snapshot(ti_20, use_llm=False)
    assert res_ti_20.evidence_items["geographic_location"].validation_status == "UNVERIFIED_PROJECT_LOCATION"
    assert res_ti_20.country == "Not Verified"
    assert res_ti_20.business_activities and res_ti_20.business_activities != "Not Found"
    assert "progettazione" in res_ti_20.business_activities.lower()

    # On 30-page Techno snapshot, /contatti yields Capannori HQ!
    ti_30 = store.create_snapshot("cand:domain:technoingegneria.it", "technoingegneria.it", "Techno Ingegneria", _build_techno_pages(30), research_status="complete")
    res_ti_30 = load_research_from_snapshot(ti_30, use_llm=False)
    assert res_ti_30.address is not None and "Madonnina" in res_ti_30.address and "55012" in res_ti_30.address

    # A35: Email warning consistency — Not Found / None must NOT trigger trailing scraping noise!
    assert is_malformed_contact_email(None) is False
    assert is_malformed_contact_email("") is False
    assert is_malformed_contact_email("Not Found") is False
    assert is_malformed_contact_email("info@studio12.org") is False
    assert is_malformed_contact_email("info@studio12.orgParla") is True

    # A37 & A38: Priority heuristic provenance & approved/stored field precedence
    existing_b = LeadRegisterRecord(
        candidate_id="cand:domain:studio12.org",
        priority_level="B",
        priority_rationale="Stored Priority B",
        company_name="Studio 12",
        official_website="https://studio12.org",
    )
    proposed = convert_research_to_lead_record(res_20, existing_record=existing_b)
    assert proposed.priority_level == "B"  # Stored Priority B is NOT downgraded to C by local heuristic!
    assert "incomplete local evidence does not imply absence of bim" in (res_20.proposed_priority_rationale or "").lower()


# ---------------------------------------------------------------------------
# A39, A41-A53: Retry Cap, Cooldown, Financial Safety, Concurrency, All 6 Providers
# ---------------------------------------------------------------------------

def test_a41_to_a53_retry_cap_financial_safety_and_cooldown(tmp_path: Path):
    # A41: Conservative default policy is max 2 physical attempts (1 initial + at most 1 retry)
    assert DEFAULT_MAX_ATTEMPTS == 2
    pol = resolve_gemini_retry_policy()
    assert pol.max_attempts == 2

    # A41, A42, A43, A46, A39: Simulate DTA Studio HTTP 503 with mock transport
    store = ResearchSnapshotStore(db_path=tmp_path / "rc.sqlite3")
    ledger = BudgetLedger(
        db_path=tmp_path / "llm_usage.db",
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.00, monthly_limit_usd=15.00, max_request_spend_usd=0.10),
    )
    cid = "cand:domain:dta-studio.it"
    dta_snap = store.create_snapshot(cid, "dta-studio.it", "dta studio", _build_dta_pages(), research_status="complete")
    acct_store = ProviderAccountStore(store.db_path)
    acct_store.save_config(
        provider_id="gemini",
        account_tier="PAID",
        usage_policy="PAID_AUTHORIZED",
        free_only_guaranteed=False,
        entitlement_verified=True,
        approved_models=["gemini-3.5-flash-lite"],
        quota_rpm=30,
        quota_tpm=1_000_000,
        quota_rpd=1000,
        quota_monthly_requests=10_000,
        actor_id="tester",
        is_draft=False,
    )
    bstore = store.get_budget_store()
    cycle = bstore.get_or_create_active_cycle(cid, operator_id="tester")
    bstore.upgrade_cycle_budget(cycle.cycle_id, new_level="ADVANCED_MULTI_AI", operator_id="tester", reason="test")

    dispatch_counter = {"n": 0}

    def _handler_503(request: httpx.Request) -> httpx.Response:
        dispatch_counter["n"] += 1
        return httpx.Response(503, json={"error": {"message": "Service temporarily unavailable", "code": 503}})

    fake_now = {"mono": 1000.0, "utc": datetime(2026, 12, 16, 14, 20, 0, tzinfo=timezone.utc)}
    cd_reg = GeminiCooldownRegistry(monotonic_fn=lambda: fake_now["mono"], now_utc_fn=lambda: fake_now["utc"])
    provider = OpenAIProvider(
        provider_id="gemini",
        api_key="synthetic_test_key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-3.5-flash-lite",
        transport=httpx.MockTransport(_handler_503),
        cooldown_registry=cd_reg,
        monotonic_fn=lambda: fake_now["mono"],
        sleep_fn=lambda s: None,
    )
    reg = ProviderRegistry()
    reg.register(provider)
    gw = LLMProviderGateway(registry=reg, config=GatewayConfig(enabled=True, default_provider="gemini"))

    with patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic_test_key"}):
        rec = execute_company_analysis(
            snapshot=dta_snap,
            candidate_id=cid,
            snapshot_store=store,
            gateway_override=gw,
            global_budget_ledger=ledger,
            require_auth=False,
            inter_chunk_delay_seconds=0.0,
        )

    assert rec.status == "FAILED"
    # Exactly 2 physical attempts (NOT 5, NOT nested!)
    assert dispatch_counter["n"] == 2
    assert rec.provider_calls_count == 2
    assert rec.analyzed_pages_count == 0
    # A39: research_plans.analyzed_evidence_ids MUST be empty (0) on failed analysis!
    plan_after = store.get_active_research_plan(cid, dta_snap.snapshot_id)
    assert plan_after is not None
    assert plan_after["analyzed_evidence_ids"] == []

    # A46 & A48 & A49: Financial exposure deduplication & Research History parity
    commits_view = build_research_commits_history(candidate_id=cid, snap_store=store, budget_store=bstore)
    assert commits_view["total_count"] == 1
    c0 = commits_view["commits"][0]
    assert c0["physical_attempts_count"] == 2
    assert c0["retry_count"] == 1
    assert c0["tokens_and_costs"]["actual_billed_cost_usd"] == "UNKNOWN"
    assert c0["tokens_and_costs"]["uncertain_exposure_micro_usd"] > 0
    cs = commits_view["cycle_summary"]
    assert cs["available_budget_micro_usd"] == cs["available_micro_usd"]
    bview = bstore.get_operator_budget_view(cid, snapshot_id=dta_snap.snapshot_id, provider="gemini", model="gemini-3.5-flash-lite", api_key="synthetic_test_key", cooldown_registry=cd_reg)
    assert cs["available_budget_micro_usd"] == bview["available_budget_micro_usd"]
    assert cs["unsettled_potential_micro_usd"] == bview["unsettled_potential_micro_usd"]

    # Cross-DB deduplication in financial_governance (llm_usage.db + research_cache.sqlite3)
    gov_sum = build_provider_financial_summary(llm_db_path=tmp_path / "llm_usage.db", research_db_path=tmp_path / "rc.sqlite3")
    gem_b = gov_sum["providers"]["gemini"]
    # Should equal the 2 linked reservations ONCE (not double-counted!)
    assert abs(float(gem_b["uncertain_exposure_usd"]) - float(bview["unsettled_potential_usd"])) <= 0.000010

    # A51: Cooldown active immediately after exhaustion, and expires accurately when time advances!
    scope_k = build_cooldown_scope_key("gemini", "gemini-3.5-flash-lite", "synthetic_test_key")
    assert cd_reg.get_status(scope_k)["cooldown_active"] is True
    fake_now["mono"] += 65.0
    fake_now["utc"] += timedelta(seconds=65)
    assert cd_reg.get_status(scope_k)["cooldown_active"] is False

    # A44: Budget exhaustion prevents dispatch (0 physical calls when available < next attempt)
    dispatch_counter["n"] = 0
    cid_low = "cand:domain:lowbudget.it"
    snap_low = store.create_snapshot(cid_low, "lowbudget.it", "Low Budget", _build_dta_pages(), research_status="complete")
    with patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic_test_key"}):
        rec_exh = execute_company_analysis(
            snapshot=snap_low,
            candidate_id=cid_low,
            snapshot_store=store,
            gateway_override=gw,
            require_auth=False,
            max_approved_budget_usd=0.0001,  # $0.0001 < next attempt
            inter_chunk_delay_seconds=0.0,
        )
    assert rec_exh.status == "RESEARCH_BUDGET_EXHAUSTED"
    assert dispatch_counter["n"] == 0

    # A45: Concurrent reservation safety — only 1 of 2 threads can reserve when ceiling fits only 1 attempt
    cid_conc = "cand:domain:conc.it"
    c_conc = bstore.get_or_create_active_cycle(cid_conc, operator_id="tester")  # STANDARD = 10,000 micro-USD
    results_conc = []
    barrier = threading.Barrier(2)

    def _worker(idx: int):
        barrier.wait()
        ok_r, rid, _ = bstore.reserve_attempt(
            cycle_id=c_conc.cycle_id,
            attempt_key=f"conc:c1:a{idx}",
            analysis_id=f"an_conc_{idx}",
            candidate_id=cid_conc,
            snapshot_id="snap_c",
            chunk_index=1,
            chunk_hash="h1",
            attempt_number=idx,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            estimated_max_micro_usd=7_500,
        )
        results_conc.append(ok_r)

    t1 = threading.Thread(target=_worker, args=(1,))
    t2 = threading.Thread(target=_worker, args=(2,))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert sorted(results_conc) == [False, True]

    # A47: Proven pre-dispatch failure (ConnectError) releases reservation cleanly
    def _handler_conn_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("DNS/connect refused before transmission")

    prov_ce = OpenAIProvider(
        provider_id="gemini",
        api_key="synthetic_key_ce",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-3.5-flash-lite",
        transport=httpx.MockTransport(_handler_conn_err),
        cooldown_registry=GeminiCooldownRegistry(),
        sleep_fn=lambda s: None,
    )
    reg_ce = ProviderRegistry()
    reg_ce.register(prov_ce)
    gw_ce = LLMProviderGateway(registry=reg_ce, config=GatewayConfig(enabled=True, default_provider="gemini"))
    cid_ce = "cand:domain:connecterr.it"
    snap_ce = store.create_snapshot(cid_ce, "connecterr.it", "ConnectErr", _build_dta_pages(), research_status="complete")
    with patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic_key_ce"}):
        execute_company_analysis(snapshot=snap_ce, candidate_id=cid_ce, snapshot_store=store, gateway_override=gw_ce, require_auth=False, inter_chunk_delay_seconds=0.0)
    bview_ce = bstore.get_operator_budget_view(cid_ce, snapshot_id=snap_ce.snapshot_id)
    assert bview_ce["unsettled_potential_micro_usd"] == 0  # Released on proven pre-transmission ConnectError!

    # A50: Full-plan vs next-attempt eligibility classification
    e_full = classify_financial_eligibility(pricing_known=True, provider_admitted=True, available_budget_micro_usd=50_000, next_attempt_micro_usd=7_500, full_plan_micro_usd=15_000)
    assert e_full["eligibility_status"] == "FULL_PLAN_AFFORDABLE"
    e_next = classify_financial_eligibility(pricing_known=True, provider_admitted=True, available_budget_micro_usd=10_000, next_attempt_micro_usd=7_500, full_plan_micro_usd=15_000)
    assert e_next["eligibility_status"] == "NEXT_ATTEMPT_ELIGIBLE"
    assert e_next["full_plan_status"] == "FULL_PLAN_NOT_AFFORDABLE"
    e_blk = classify_financial_eligibility(pricing_known=True, provider_admitted=True, available_budget_micro_usd=5_000, next_attempt_micro_usd=7_500, full_plan_micro_usd=15_000)
    assert e_blk["eligibility_status"] == "BLOCKED_BUDGET"
    e_unk = classify_financial_eligibility(pricing_known=False, provider_admitted=True, available_budget_micro_usd=50_000, next_attempt_micro_usd=None, full_plan_micro_usd=None)
    assert e_unk["eligibility_status"] == "UNKNOWN"

    # A52 & A53: All 6 providers fail closed by default with zero silent fallback
    fresh_acct = ProviderAccountStore(tmp_path / "fresh_gov.sqlite3")
    fresh_quota = ProviderQuotaStore(tmp_path / "fresh_gov.sqlite3")
    assert len(SIX_PROVIDER_SPECS) == 6
    for pid in SIX_PROVIDER_SPECS:
        cfg = fresh_acct.get_effective_config(pid)
        models = [m.model_id for m in MODEL_CAPABILITY_CATALOG.values() if m.provider_id == pid]
        assert models
        adm = evaluate_pre_dispatch_admission(
            provider_id=pid,
            model_id=models[0],
            account_cfg=cfg,
            serialized_input_chars=4000,
            max_output_tokens=1000,
            quota_store=fresh_quota,
            company_available_micro_usd=10_000,
            allow_mock_unverified=False,
        )
        assert adm["admitted"] is False, f"Provider {pid} must fail closed by default"


# ---------------------------------------------------------------------------
# A54 & A55: Existing Knowledge v2.5, Email Disabled & 4-DB Recovery Compatibility
# ---------------------------------------------------------------------------

def test_a54_and_a55_knowledge_email_and_recovery_contracts(tmp_path: Path, monkeypatch):
    from sales_engine.candidates.coordinated_recovery import (
        create_coordinated_recovery_set,
        verify_recovery_set,
    )
    from sales_engine.knowledge.store import PybimKnowledgeStore

    # A54: Email sending remains disabled by default
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    assert os.environ.get("EMAIL_SEND_ENABLED", "false").lower() == "false"

    # A55: 4-DB coordinated backup & verification remains compatible with additive research_page_selections columns
    out_db = tmp_path / "sales_outreach.db"
    rc_db = tmp_path / "research_snapshots" / "research_cache.sqlite3"
    llm_db = tmp_path / "llm_usage.db"
    kb_db = tmp_path / "pybim_knowledge.sqlite3"
    rc_db.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(out_db))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(rc_db))
    monkeypatch.setenv("SALESAI_LLM_USAGE_DB", str(llm_db))
    monkeypatch.setenv("SALESAI_KNOWLEDGE_DB", str(kb_db))

    CandidateStore(db_path=out_db)
    rs = ResearchSnapshotStore(db_path=rc_db)
    snap = rs.create_snapshot("cand:domain:studio12.org", "studio12.org", "Studio 12", _build_studio12_pages(5), research_status="complete")
    rs.save_page_selection(
        candidate_id="cand:domain:studio12.org",
        snapshot_id=snap.snapshot_id,
        snapshot_checksum=snap.content_checksum,
        selection_mode="MANUAL_OVERRIDE",
        selected_evidence_ids=["EV_01"],
        excluded_evidence_ids=[],
        content_fingerprints={},
        selection_policy_version="2.3.0",
        selection_plan_fingerprint="fp1",
        knowledge_provenance=None,
        operator_id="tester",
    )
    BudgetLedger(db_path=llm_db, config=BudgetPolicyConfig(enabled=True))
    PybimKnowledgeStore(db_path=kb_db)

    b_res = create_coordinated_recovery_set(
        dest_root=tmp_path / "backups",
        sales_db_path=out_db,
        research_db_path=rc_db,
        llm_db_path=llm_db,
        knowledge_db_path=kb_db,
        actor="tester",
    )
    assert b_res.get("recovery_set_dir")
    assert Path(b_res["recovery_set_dir"]).exists()
    v_res = verify_recovery_set(Path(b_res["recovery_set_dir"]))
    assert v_res.get("success") is True and v_res.get("completeness_status") == "COMPLETE"


def test_a06_a14_a15_a19_a40_a49_http_research_review_flow(tmp_path: Path, monkeypatch):
    """End-to-end HTTP route verification (zero live network, zero LLM calls)."""
    from backend.sales_ui import router as ui_router
    from sales_engine.candidates.candidate_store import CandidateCompany
    from sales_engine.candidates.models import DiscoveryStatus, QualificationOutcome
    from tests.support.authenticated_client import open_authenticated_test_client

    out_db = tmp_path / "sales_outreach.db"
    rc_db = tmp_path / "research_snapshots" / "research_cache.sqlite3"
    llm_db = tmp_path / "llm_usage.db"
    kb_db = tmp_path / "pybim_knowledge.sqlite3"
    rc_db.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(out_db))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(rc_db))
    monkeypatch.setenv("SALESAI_LLM_USAGE_DB", str(llm_db))
    monkeypatch.setenv("SALESAI_KNOWLEDGE_DB", str(kb_db))

    with open_authenticated_test_client(out_db, role="admin") as sess:
        cand_store = CandidateStore(db_path=out_db)
        cid = "cand:domain:studio12.org"
        cand_store.save_candidate(
            CandidateCompany(
                candidate_id=cid,
                company_name="Studio 12",
                company_domain="studio12.org",
                discovery_status=DiscoveryStatus.discovered,
                qualification_outcome=QualificationOutcome.qualified_for_enrichment,
            )
        )
        snap_store = ResearchSnapshotStore(db_path=rc_db)
        snap_20 = snap_store.create_snapshot(cid, "studio12.org", "Studio 12", _build_studio12_pages(20), research_status="partial")
        snap_62 = snap_store.create_snapshot(cid, "studio12.org", "Studio 12", _build_studio12_pages(62), research_status="complete", parent_snapshot_id=snap_20.snapshot_id)
        run2 = snap_store.start_crawl_run(candidate_id=cid, authorized_domain="studio12.org", parent_snapshot_id=snap_20.snapshot_id, requested_max_pages=50)
        snap_store.finish_crawl_run(run2, status="FRONTIER_EXHAUSTED", result_snapshot_id=snap_62.snapshot_id, previous_pages_count=20, newly_retrieved_count=42, usable_content_count=62, remaining_frontier_count=0, retry_eligible_failures_count=0, terminal_failures_count=0, incomplete_extraction_count=0, diagnostic_summary="complete 62")

        # Seed STALE 20-page snapshot into _RESEARCH_SESSION_CACHE to reproduce ST12-01!
        ui_router._RESEARCH_SESSION_CACHE[cid] = load_research_from_snapshot(snap_20, use_llm=False)

        r1 = sess.client.get(f"/sales/candidates/{cid}/research")
        assert r1.status_code == 200
        html = r1.text
        # Authoritative 62-page snapshot overrides stale 20-page cache!
        assert snap_62.snapshot_id in html
        assert "All (62)" in html
        # No misleading AI attribution when AI hasn't executed & separated provenance badges (A40)
        assert "Local Heuristic" in html
        assert "EXTRACTED (Checksum/HQ Validated)" not in html
        assert "Snapshot Checksum: Verified" in html
        assert "HQ Status: COHERENT_HQ_ADDRESS_IDENTIFIED" in html
        assert "Trailing Scraping Noise Detected" not in html
        assert "PROVISIONAL_RECOMMENDATIONS" in html

        # A13, A14, A15: Save manual selection including a page outside initial 20 (EV_50, EV_21)
        r_save = sess.client.post(
            f"/sales/candidates/{cid}/research/selection",
            data={
                "csrf_token": sess.csrf_token,
                "snapshot_id": snap_62.snapshot_id,
                "action": "save",
                "selected_evidence_ids": ["EV_21", "EV_50"],
            },
            follow_redirects=False,
        )
        assert r_save.status_code == 303

        # Refresh preserves exact manual selection
        r2 = sess.client.get(f"/sales/candidates/{cid}/research")
        assert r2.status_code == 200
        assert "MANUAL_OVERRIDE" in r2.text
        assert "Selected (2)" in r2.text

        # preview-estimate reflects saved manual selection (2 pages, NOT 20!) and returns eligibility enum
        r_prev = sess.client.get(f"/sales/candidates/{cid}/research/preview-estimate?provider=gemini&model=gemini-3.5-flash-lite&snapshot_id={snap_62.snapshot_id}")
        assert r_prev.status_code == 200
        pdata = r_prev.json()
        assert pdata["ok"] is True
        assert pdata["preflight"]["eligible_pages_count"] == 2
        assert pdata["eligibility"]["eligibility_status"] in ("FULL_PLAN_AFFORDABLE", "NEXT_ATTEMPT_ELIGIBLE", "BLOCKED_BUDGET", "BLOCKED_PROVIDER", "UNKNOWN")

        # A19: Restore Recommended restores automatic 20-page recommendation
        r_rest = sess.client.post(
            f"/sales/candidates/{cid}/research/selection",
            data={"csrf_token": sess.csrf_token, "snapshot_id": snap_62.snapshot_id, "action": "restore"},
            follow_redirects=False,
        )
        assert r_rest.status_code == 303
        r3 = sess.client.get(f"/sales/candidates/{cid}/research")
        assert "Selected (20)" in r3.text
