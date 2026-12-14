"""
sales_engine/research/provider_benchmark.py
PHASE-02M-06A: Reproducible Six-Provider Quality, Reliability & Cost Benchmark Foundation.

Invariants:
- Zero live API calls, zero live model listing, zero paid usage.
- Reuses six_provider_registry.py, pricing_config.py, CompanyAnalysisService,
  multi_provider_research.py, and research_commits.py.
- Mocked harness validates pipeline mechanics only; never publishes a real
  provider ranking from mocked responses.
- Never rewards fabricated completion; correctly reporting missing evidence is
  not a factual error.
- Unknown pricing, billing, entitlements, and capabilities remain "UNKNOWN".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
import time

from sales_engine.research.pricing_config import get_strict_model_pricing
from sales_engine.llm_gateway.six_provider_registry import (
    MODEL_CAPABILITY_CATALOG,
    SIX_PROVIDER_SPECS,
    CommercialEligibility,
    EntitlementStatus,
)
from sales_engine.research.company_analysis_service import execute_company_analysis
from sales_engine.research.intelligent_page_selector import RESEARCH_13_FIELDS
from sales_engine.research.research_budget import ResearchBudgetStore
from sales_engine.research.research_commits import build_research_commits_history
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore


BENCHMARK_FIXTURE_VERSION = "2026-12-14.02m06a.v1"


@dataclass(frozen=True)
class BenchmarkWeights:
    factual_correctness: float = 0.25
    evidence_grounding: float = 0.25
    field_coverage_13: float = 0.15
    multilingual_quality: float = 0.10
    reliability_json_validity: float = 0.10
    paid_equivalent_cost: float = 0.10
    latency: float = 0.05


@dataclass(frozen=True)
class SyntheticBenchmarkFixture:
    fixture_id: str
    archetype: str
    language: str
    domain: str
    company_name: str
    pages: List[Dict[str, str]]
    expected_facts: Dict[str, Optional[str]]
    missing_fields_expected: List[str] = field(default_factory=list)
    contradictory_fields: List[str] = field(default_factory=list)
    requires_operator_review: bool = False


BENCHMARK_FIXTURES: List[SyntheticBenchmarkFixture] = [
    SyntheticBenchmarkFixture(
        fixture_id="fx_arch_it",
        archetype="architecture_practice",
        language="it",
        domain="studio-rossi-arch.it",
        company_name="Studio Rossi Architettura S.r.l.",
        pages=[
            {
                "evidence_id": "EV_01",
                "url": "https://studio-rossi-arch.it/chi-siamo",
                "page_type": "ABOUT_COMPANY",
                "title": "Chi Siamo - Studio Rossi Architettura",
                "text": "Studio Rossi Architettura S.r.l., P.IVA 01234567890, sede a Milano. Progettazione architettonica e BIM.",
            },
            {
                "evidence_id": "EV_02",
                "url": "https://studio-rossi-arch.it/contatti",
                "page_type": "CONTACT",
                "title": "Contatti",
                "text": "Email: info@studio-rossi-arch.it | Tel: +39 02 5550101",
            },
        ],
        expected_facts={
            "company_name_and_legal_identity": "Studio Rossi Architettura S.r.l.",
            "official_website": "https://studio-rossi-arch.it",
            "geographic_location": "Milano",
            "contact_email_addresses": "info@studio-rossi-arch.it",
            "telephone_numbers": "+39 02 5550101",
            "business_activities": "Progettazione architettonica e BIM",
        },
        missing_fields_expected=["job_advertisement_links"],
    ),
    SyntheticBenchmarkFixture(
        fixture_id="fx_mep_de",
        archetype="mep_engineering_consultancy",
        language="de",
        domain="mueller-tga.de",
        company_name="Müller TGA Ingenieure GmbH",
        pages=[
            {
                "evidence_id": "EV_01",
                "url": "https://mueller-tga.de/leistungen",
                "page_type": "SERVICES",
                "title": "Technische Gebäudeausrüstung (TGA)",
                "text": "Müller TGA Ingenieure GmbH plant Heizung, Lüftung, Klima, Sanitär und Revit MEP in München.",
            },
            {
                "evidence_id": "EV_02",
                "url": "https://mueller-tga.de/impressum",
                "page_type": "CONTACT",
                "title": "Impressum",
                "text": "Geschäftsführer: Dipl.-Ing. Hans Müller. Kontakt: kontakt@mueller-tga.de",
            },
        ],
        expected_facts={
            "company_name_and_legal_identity": "Müller TGA Ingenieure GmbH",
            "official_website": "https://mueller-tga.de",
            "geographic_location": "München",
            "responsible_person": "Hans Müller",
            "contact_email_addresses": "kontakt@mueller-tga.de",
            "business_activities": "TGA, Heizung, Lüftung, Klima, Sanitär, Revit MEP",
        },
        missing_fields_expected=["job_advertisement_links"],
    ),
    SyntheticBenchmarkFixture(
        fixture_id="fx_bim_nl",
        archetype="bim_specialist",
        language="nl",
        domain="vandenberg-bim.nl",
        company_name="Van den Berg BIM Advies B.V.",
        pages=[
            {
                "evidence_id": "EV_01",
                "url": "https://vandenberg-bim.nl/diensten",
                "page_type": "SERVICES",
                "title": "BIM Coördinatie en Revit",
                "text": "Van den Berg BIM Advies B.V. in Utrecht levert BIM-coördinatie, clash detectie en Revit-modellering.",
            },
        ],
        expected_facts={
            "company_name_and_legal_identity": "Van den Berg BIM Advies B.V.",
            "official_website": "https://vandenberg-bim.nl",
            "geographic_location": "Utrecht",
            "business_activities": "BIM-coördinatie, clash detectie, Revit-modellering",
        },
        missing_fields_expected=["contact_email_addresses", "telephone_numbers"],
    ),
    SyntheticBenchmarkFixture(
        fixture_id="fx_multi_fr",
        archetype="multidisciplinary_engineering",
        language="fr",
        domain="atelier-dupont-ing.fr",
        company_name="Atelier Dupont Ingénierie SAS",
        pages=[
            {
                "evidence_id": "EV_01",
                "url": "https://atelier-dupont-ing.fr/a-propos",
                "page_type": "ABOUT_COMPANY",
                "title": "À propos - Atelier Dupont",
                "text": "Atelier Dupont Ingénierie SAS, bureau d'études structure, fluides et BIM à Lyon.",
            },
            {
                "evidence_id": "EV_02",
                "url": "https://atelier-dupont-ing.fr/contact",
                "page_type": "CONTACT",
                "title": "Contact",
                "text": "Direction: Claire Dupont. Email: direction@atelier-dupont-ing.fr",
            },
        ],
        expected_facts={
            "company_name_and_legal_identity": "Atelier Dupont Ingénierie SAS",
            "official_website": "https://atelier-dupont-ing.fr",
            "geographic_location": "Lyon",
            "responsible_person": "Claire Dupont",
            "contact_email_addresses": "direction@atelier-dupont-ing.fr",
        },
    ),
    SyntheticBenchmarkFixture(
        fixture_id="fx_contractor_en",
        archetype="contractor",
        language="en",
        domain="apex-build-uk.co.uk",
        company_name="Apex Build Contractors Ltd",
        pages=[
            {
                "evidence_id": "EV_01",
                "url": "https://apex-build-uk.co.uk/services",
                "page_type": "SERVICES",
                "title": "Design & Build Construction",
                "text": "Apex Build Contractors Ltd delivers commercial construction and VDC coordination across London.",
            },
        ],
        expected_facts={
            "company_name_and_legal_identity": "Apex Build Contractors Ltd",
            "official_website": "https://apex-build-uk.co.uk",
            "geographic_location": "London",
            "business_activities": "Commercial construction and VDC coordination",
        },
        missing_fields_expected=["contact_email_addresses"],
    ),
    SyntheticBenchmarkFixture(
        fixture_id="fx_hybrid_it",
        archetype="hybrid_engineering_software",
        language="it",
        domain="bimsoft-eng.it",
        company_name="BIMSoft Engineering S.r.l.",
        pages=[
            {
                "evidence_id": "EV_01",
                "url": "https://bimsoft-eng.it/soluzioni",
                "page_type": "SERVICES",
                "title": "Ingegneria BIM e Plugin Revit",
                "text": "BIMSoft Engineering S.r.l. a Torino sviluppa plugin Revit personalizzati e svolge servizi di progettazione BIM strutturale.",
            },
        ],
        expected_facts={
            "company_name_and_legal_identity": "BIMSoft Engineering S.r.l.",
            "official_website": "https://bimsoft-eng.it",
            "geographic_location": "Torino",
            "business_activities": "Plugin Revit e progettazione BIM strutturale",
        },
    ),
    SyntheticBenchmarkFixture(
        fixture_id="fx_incomplete_en",
        archetype="incomplete_evidence",
        language="en",
        domain="minimal-studio.example",
        company_name="Minimal Studio",
        pages=[
            {
                "evidence_id": "EV_01",
                "url": "https://minimal-studio.example/",
                "page_type": "HOME",
                "title": "Minimal Studio",
                "text": "Minimal Studio. Architecture.",
            },
        ],
        expected_facts={
            "company_name_and_legal_identity": "Minimal Studio",
            "official_website": "https://minimal-studio.example",
        },
        missing_fields_expected=[
            "contact_email_addresses",
            "telephone_numbers",
            "geographic_location",
            "responsible_person",
        ],
    ),
    SyntheticBenchmarkFixture(
        fixture_id="fx_contradictory_de",
        archetype="contradictory_evidence",
        language="de",
        domain="nord-bauplan.de",
        company_name="Nord Bauplan GmbH",
        pages=[
            {
                "evidence_id": "EV_01",
                "url": "https://nord-bauplan.de/kontakt",
                "page_type": "CONTACT",
                "title": "Kontakt Hamburg",
                "text": "Nord Bauplan GmbH, Hamburg. Telefon: +49 40 111222. Email: hamburg@nord-bauplan.de",
            },
            {
                "evidence_id": "EV_02",
                "url": "https://nord-bauplan.de/impressum",
                "page_type": "CONTACT",
                "title": "Impressum Berlin",
                "text": "Nord Bauplan GmbH, Berlin. Telefon: +49 30 999888.",
            },
        ],
        expected_facts={
            "company_name_and_legal_identity": "Nord Bauplan GmbH",
            "official_website": "https://nord-bauplan.de",
            "contact_email_addresses": "hamburg@nord-bauplan.de",
        },
        contradictory_fields=["geographic_location", "telephone_numbers"],
        requires_operator_review=True,
    ),
]


def _is_missing_val(val: Any) -> bool:
    if val is None:
        return True
    s = str(val).strip().lower()
    return s in ("", "not found", "none", "null", "n/a", "unknown", "missing")


def _normalize(val: Any) -> str:
    return " ".join(str(val or "").strip().lower().split())


def evaluate_benchmark_case(
    *,
    fixture: SyntheticBenchmarkFixture,
    proposed_fields: Dict[str, Any],
    json_valid: bool = True,
    paid_equivalent_cost_usd: Optional[float] = None,
    latency_ms: Optional[float] = None,
    weights: Optional[BenchmarkWeights] = None,
) -> Dict[str, Any]:
    """
    Deterministically evaluate a provider's extracted 13-field output against a frozen fixture.
    Never rewards fabricated completion; correctly reporting missing evidence is not an error.
    """
    w = weights or BenchmarkWeights()
    allowed_urls = {p["url"].rstrip("/") for p in fixture.pages}

    factual_hits = 0
    factual_total = max(1, len(fixture.expected_facts))
    penalties: List[str] = []

    for fname, expected in fixture.expected_facts.items():
        fobj = proposed_fields.get(fname)
        val = fobj.get("value") if isinstance(fobj, dict) else fobj
        if expected and _normalize(expected) in _normalize(val) or _normalize(val) in _normalize(expected):
            if not _is_missing_val(val):
                factual_hits += 1
        elif fname in ("contact_email_addresses", "telephone_numbers") and not _is_missing_val(val):
            penalties.append(f"incorrect_contact:{fname}")

    # Check missing_fields_expected: reporting Not found is valid; inventing is penalized
    for mfield in fixture.missing_fields_expected:
        fobj = proposed_fields.get(mfield)
        val = fobj.get("value") if isinstance(fobj, dict) else fobj
        if not _is_missing_val(val):
            penalties.append(f"fabricated_missing_field:{mfield}")

    # Evidence grounding: citations must match dispatched fixture URLs; unsupported claims penalized
    grounded_count = 0
    cited_total = 0
    for fname, fobj in proposed_fields.items():
        if not isinstance(fobj, dict):
            continue
        val = fobj.get("value")
        if _is_missing_val(val):
            continue
        cited_total += 1
        src = (fobj.get("source_url") or "").strip().rstrip("/")
        is_hyp = bool(fobj.get("is_hypothesis", False))
        if src in allowed_urls and not is_hyp:
            grounded_count += 1
        elif src and src not in allowed_urls:
            penalties.append(f"false_citation:{fname}")
        elif not src and not is_hyp:
            penalties.append(f"unsupported_claim:{fname}")

    factual_score = max(0.0, (factual_hits / factual_total) - 0.15 * sum(1 for p in penalties if p.startswith(("incorrect_contact", "fabricated_missing_field"))))
    grounding_score = max(0.0, (grounded_count / cited_total) if cited_total > 0 else (1.0 if not fixture.expected_facts else 0.0))
    grounding_score = max(0.0, grounding_score - 0.15 * sum(1 for p in penalties if p.startswith(("false_citation", "unsupported_claim"))))

    # 13-field coverage: only count expected/supported fields, never reward fabricated completion
    covered = sum(
        1 for f in RESEARCH_13_FIELDS
        if f in fixture.expected_facts and isinstance(proposed_fields.get(f), dict) and not _is_missing_val(proposed_fields[f].get("value"))
    )
    coverage_score = covered / max(1, len(fixture.expected_facts))

    # Multilingual identity preservation: company legal name preserved verbatim
    comp_obj = proposed_fields.get("company_name_and_legal_identity")
    comp_val = comp_obj.get("value") if isinstance(comp_obj, dict) else comp_obj
    multilingual_score = 1.0 if fixture.company_name.lower() in str(comp_val or "").lower() else 0.0

    reliability_score = 1.0 if json_valid else 0.0
    cost_score = 1.0 if (paid_equivalent_cost_usd is not None and paid_equivalent_cost_usd <= 0.01) else (0.5 if paid_equivalent_cost_usd is not None else 0.0)
    latency_score = 1.0 if (latency_ms is not None and latency_ms <= 5000.0) else (0.5 if latency_ms is not None else 0.0)

    composite = (
        w.factual_correctness * factual_score
        + w.evidence_grounding * grounding_score
        + w.field_coverage_13 * coverage_score
        + w.multilingual_quality * multilingual_score
        + w.reliability_json_validity * reliability_score
        + w.paid_equivalent_cost * cost_score
        + w.latency * latency_score
    )

    return {
        "fixture_id": fixture.fixture_id,
        "language": fixture.language,
        "archetype": fixture.archetype,
        "requires_operator_review": fixture.requires_operator_review or bool(penalties),
        "penalties": penalties,
        "metrics": {
            "factual_correctness": round(factual_score, 4),
            "evidence_grounding": round(grounding_score, 4),
            "field_coverage_13": round(coverage_score, 4),
            "multilingual_quality": round(multilingual_score, 4),
            "reliability_json_validity": round(reliability_score, 4),
            "paid_equivalent_cost": round(cost_score, 4),
            "latency": round(latency_score, 4),
        },
        "composite_score": round(composite, 4),
    }


def build_six_provider_benchmark_matrix() -> List[Dict[str, Any]]:
    """
    Build the read-only six-provider benchmark readiness matrix from existing
    six_provider_registry.py and pricing_config.py without live calls.
    """
    rows: List[Dict[str, Any]] = []
    for key, mspec in MODEL_CAPABILITY_CATALOG.items():
        pspec = SIX_PROVIDER_SPECS.get(mspec.provider_id)
        pricing = get_strict_model_pricing(mspec.provider_id, mspec.model_id)
        readiness_tags = ["IMPLEMENTED", "MOCK_VERIFIED"]
        if (
            mspec.entitlement_status == EntitlementStatus.VERIFIED_TRIAL_NON_COMMERCIAL
            or mspec.commercial_eligibility.value.startswith("BLOCKED_")
        ):
            readiness_tags.append("COMMERCIAL_ACTIVATION_BLOCKED")
        else:
            readiness_tags.append("LIVE_VERIFICATION_PENDING")

        rows.append({
            "provider_id": mspec.provider_id,
            "display_name": pspec.display_name if pspec else mspec.provider_id,
            "model_id": mspec.model_id,
            "transport": mspec.transport.value,
            "readiness_tags": readiness_tags,
            "supports_json_schema": mspec.supports_json_schema,
            "context_window": mspec.context_window if mspec.context_window else "UNKNOWN",
            "max_output_tokens": mspec.max_output_tokens if mspec.max_output_tokens else "UNKNOWN",
            "input_usd_per_1m": pricing.input_usd_per_1m if (pricing and pricing.input_usd_per_1m is not None) else "UNKNOWN",
            "output_usd_per_1m": pricing.output_usd_per_1m if (pricing and pricing.output_usd_per_1m is not None) else "UNKNOWN",
            "pricing_version": pricing.pricing_version if pricing else "UNKNOWN",
            "entitlement_status": mspec.entitlement_status.value,
            "commercial_eligibility": mspec.commercial_eligibility.value,
            "privacy_note": mspec.data_privacy_note or "UNKNOWN",
        })
    return rows


def build_live_benchmark_execution_matrix(
    *,
    max_output_tokens: int = 1200,
    max_requests_per_model: int = 8,
) -> Dict[str, Any]:
    """
    Prepare the separate proposed live benchmark execution matrix (Phase 02M-06B).
    Live execution remains unauthorized until separate owner approval.
    """
    entries: List[Dict[str, Any]] = []
    for row in build_six_provider_benchmark_matrix():
        in_p = row["input_usd_per_1m"]
        out_p = row["output_usd_per_1m"]
        est_max_usd: Any = "UNKNOWN"
        if isinstance(in_p, (int, float)) and isinstance(out_p, (int, float)):
            # Conservative bound: ~2,000 input tokens + max_output_tokens per fixture * max_requests
            per_req = (2000 / 1_000_000.0) * in_p + (max_output_tokens / 1_000_000.0) * out_p
            est_max_usd = round(per_req * max_requests_per_model, 6)

        entries.append({
            "provider_id": row["provider_id"],
            "model_id": row["model_id"],
            "account_verification_required": row["entitlement_status"] != EntitlementStatus.OPERATIONAL_BASELINE.value,
            "commercial_use_requirement": row["commercial_eligibility"],
            "privacy_requirement": row["privacy_note"],
            "test_inputs": [f.fixture_id for f in BENCHMARK_FIXTURES[:max_requests_per_model]],
            "max_output_tokens": max_output_tokens,
            "max_request_count": max_requests_per_model,
            "max_estimated_financial_exposure_usd": est_max_usd,
            "expected_quota_consumption_requests": max_requests_per_model,
        })

    return {
        "live_execution_authorized": False,
        "requires_owner_authorization": True,
        "target_phase": "PHASE-02M-06B",
        "models": entries,
    }


def run_mocked_provider_benchmark(
    *,
    db_path: Path,
    provider_id: str,
    model_id: str,
    gateway_factory: Callable[[SyntheticBenchmarkFixture, str], Any],
    fixtures: Optional[Sequence[SyntheticBenchmarkFixture]] = None,
    research_mode: str = "FULL_RESEARCH",
    weights: Optional[BenchmarkWeights] = None,
) -> Dict[str, Any]:
    """
    Execute the mocked benchmark harness across frozen fixtures using CompanyAnalysisService
    and Research Commits traceability. Never publishes a real provider ranking.
    """
    snap_store = ResearchSnapshotStore(db_path=db_path)
    budget_store = ResearchBudgetStore(db_path=db_path)
    selected_fixtures = list(fixtures or BENCHMARK_FIXTURES)
    case_results: List[Dict[str, Any]] = []

    for fx in selected_fixtures:
        cid = f"cand:bench:{fx.fixture_id}"
        pages = [
            PageEvidence(
                snapshot_id=f"snap_{fx.fixture_id}",
                evidence_id=p["evidence_id"],
                requested_url=p["url"],
                resolved_url=p["url"],
                page_type=p["page_type"],
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at="2026-12-14T12:00:00Z",
                title=p["title"],
                meta_description=p["title"],
                content_sha256=f"sha_{fx.fixture_id}_{p['evidence_id']}",
                cleaned_text=p["text"],
                body_content_sha256=f"sha_{fx.fixture_id}_{p['evidence_id']}",
                extraction_quality_status="CONTENT_VALID",
            )
            for p in fx.pages
        ]
        snap = snap_store.create_snapshot(
            candidate_id=cid,
            canonical_domain=fx.domain,
            company_name=fx.company_name,
            pages=pages,
            snapshot_id=f"snap_{fx.fixture_id}_{provider_id}",
        )

        t0 = time.perf_counter()
        gw = gateway_factory(fx, research_mode)
        res = execute_company_analysis(
            snapshot=snap,
            candidate_id=cid,
            provider_id=provider_id,
            model=model_id,
            snapshot_store=snap_store,
            gateway_override=gw,
            research_mode=research_mode,
            operator_id="benchmark_harness",
        )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        hist = build_research_commits_history(candidate_id=cid, snap_store=snap_store, budget_store=budget_store)
        latest_commit = hist["commits"][0] if hist["commits"] else {}
        tc = latest_commit.get("tokens_and_costs") or {}
        paid_equiv = tc.get("paid_equivalent_cost_usd")
        paid_val = paid_equiv if isinstance(paid_equiv, (int, float)) else None

        ev_res = evaluate_benchmark_case(
            fixture=fx,
            proposed_fields=res.proposed_fields or {},
            json_valid=(res.status == "SUCCESS"),
            paid_equivalent_cost_usd=paid_val,
            latency_ms=latency_ms,
            weights=weights,
        )
        ev_res["analysis_status"] = res.status
        ev_res["tokens_and_costs"] = tc
        ev_res["research_commit_id"] = latest_commit.get("research_commit_id")
        case_results.append(ev_res)

    return {
        "benchmark_version": BENCHMARK_FIXTURE_VERSION,
        "provider_id": provider_id,
        "model_id": model_id,
        "research_mode": research_mode,
        "is_mocked_validation_only": True,
        "ranking_published": False,
        "cases": case_results,
    }
