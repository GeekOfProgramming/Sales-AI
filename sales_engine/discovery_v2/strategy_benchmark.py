"""
sales_engine/discovery_v2/strategy_benchmark.py
PHASE-02A-06: Deterministic Discovery Strategy Benchmark Dataset & Runner.

Evaluates DiscoveryStrategyProfile, build_strategy_query_plan,
score_candidate_strategically, StrategicEvidenceStore, KnowledgeContextCoordinator,
and VocabularyConsumerAdapter against independently labelled frozen fixtures.

Zero paid provider calls, zero live network requests, zero scorer tuning.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple

from sales_engine.discovery.strategy_query_builder import build_strategy_query_plan
from sales_engine.discovery_v2.strategic_scorer import (
    StrategicEvidenceRecord,
    StrategicEvidenceStore,
    StrategicObservation,
    score_candidate_strategically,
)
from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from sales_engine.knowledge import (
    VOCABULARY_CHECKSUM,
    VOCABULARY_VERSION,
    FrozenKnowledgeSession,
)

BENCHMARK_DATASET_VERSION = "1.0.0"
POSITIVE_RELEVANCE_SCORE_THRESHOLD = 40  # medium_fit (>=40)


@dataclass(frozen=True)
class BenchmarkFixture:
    fixture_id: str
    category: str
    source_kind: Literal["synthetic", "documented_observation"]
    candidate_id: str
    company_name: str
    domain: str
    language: str
    observations: Tuple[StrategicObservation, ...]
    expected_relevant: Optional[bool]  # None => N/A for binary P/R (evaluated separately)
    expected_insufficient_evidence: bool = False
    is_excluded_or_suppressed: bool = False
    notes: str = ""


def _obs(url: str, title: str, snippet: str, *, country: str = "", email: Optional[str] = None) -> StrategicObservation:
    return StrategicObservation(
        url=url,
        title=title,
        snippet=snippet,
        is_official_site=True,
        country=country,
        contact_emails=[email] if email else [],
    )


# Independently labelled frozen benchmark fixtures (frozen BEFORE running scorer)
FROZEN_BENCHMARK_FIXTURES: Tuple[BenchmarkFixture, ...] = (
    BenchmarkFixture(
        fixture_id="bm_01_bim_specialized_it",
        category="bim_specialized",
        source_kind="synthetic",
        candidate_id="cand:domain:bim-spec-it.example",
        company_name="BIM Spec Italia Srl",
        domain="bim-spec-it.example",
        language="it",
        observations=(
            _obs(
                "https://bim-spec-it.example/servizi-bim",
                "BIM Spec Italia - Modellazione e Coordinamento BIM",
                "Societa di ingegneria specializzata in modellazione BIM Revit, openBIM IFC, clash detection e appalti.",
                country="Italy",
                email="info@bim-spec-it.example",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_02_mep_consultancy_it",
        category="mep_consultancy",
        source_kind="synthetic",
        candidate_id="cand:domain:mep-studio-it.example",
        company_name="Studio Termotecnico Padano",
        domain="mep-studio-it.example",
        language="it",
        observations=(
            _obs(
                "https://mep-studio-it.example/impianti-mep",
                "Progettazione Impianti MEP e HVAC",
                "Studio tecnico progettazione impianti meccanici, elettrici, termotecnica in Revit MEP e supporto gara.",
                country="Italy",
                email="contatti@mep-studio-it.example",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_03_multidisciplinary_de",
        category="multidisciplinary",
        source_kind="synthetic",
        candidate_id="cand:domain:gesamtplan-de.example",
        company_name="Gesamtplan Ingenieure GmbH",
        domain="gesamtplan-de.example",
        language="de",
        observations=(
            _obs(
                "https://gesamtplan-de.example/bim-tga",
                "Gesamtplanung TGA und Tragwerksplanung BIM",
                "Ingenieurburo fur technische Gebaudeausrustung, Tragwerksplanung, BIM Koordination, ISO 19650 und Ausschreibungen.",
                country="Germany",
                email="info@gesamtplan-de.example",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_04_architecture_fr",
        category="architecture_practice",
        source_kind="documented_observation",
        candidate_id="cand:domain:loarchi-bench.example",
        company_name="Atelier Architecture Ouest",
        domain="loarchi-bench.example",
        language="fr",
        observations=(
            _obs(
                "https://loarchi-bench.example/agence/bureaux-tertiaire",
                "Agence d'architecture - Logement & Bureaux Tertiaire",
                "Conception architecturale, maquette numerique BIM Revit, renovation et projets tertiaires.",
                country="France",
                email="agence@loarchi-bench.example",
            ),
        ),
        expected_relevant=True,
        notes="Based on Lylian Ollivier French architecture benchmark patterns",
    ),
    BenchmarkFixture(
        fixture_id="bm_05_structural_civil_nl",
        category="structural_civil",
        source_kind="synthetic",
        candidate_id="cand:domain:construct-nl.example",
        company_name="Van Dijk Constructies BV",
        domain="construct-nl.example",
        language="nl",
        observations=(
            _obs(
                "https://construct-nl.example/constructietechniek-bim",
                "Constructietechniek en Civiele Techniek in BIM",
                "Ingenieursbureau voor constructietechniek, civiele techniek, BIM modellering, Revit en aanbestedingen.",
                country="Netherlands",
                email="info@construct-nl.example",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_06_contractor_epc_en",
        category="contractor_epc",
        source_kind="synthetic",
        candidate_id="cand:domain:epc-build-uk.example",
        company_name="Northbridge Design-Build Ltd",
        domain="epc-build-uk.example",
        language="en",
        observations=(
            _obs(
                "https://epc-build-uk.example/bim-delivery",
                "General Contractor & EPC BIM Delivery",
                "Design-build general contractor delivering large scale projects with BIM coordination, clash detection and outsourcing overflow support.",
                country="United Kingdom",
                email="tenders@epc-build-uk.example",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_07_energy_infra_de_at",
        category="energy_infrastructure",
        source_kind="synthetic",
        candidate_id="cand:domain:alpen-infra.example",
        company_name="Alpen Infrastruktur ZT GmbH",
        domain="alpen-infra.example",
        language="de",
        observations=(
            _obs(
                "https://alpen-infra.example/bahnbau-openbim",
                "Infrastruktur Bahnbau und Energietechnik",
                "Ingenieurburo fur Infrastruktur, Bahnbau, Energietechnik mit openBIM IFC und Vergabe.",
                country="Austria",
                email="office@alpen-infra.example",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_08_small_practice_it",
        category="small_practice",
        source_kind="synthetic",
        candidate_id="cand:domain:piccolo-studio.example",
        company_name="Studio Rossi Impianti",
        domain="piccolo-studio.example",
        language="it",
        observations=(
            _obs(
                "https://piccolo-studio.example/servizi",
                "Studio Rossi - Impianti e BIM",
                "Studio tecnico progettazione impianti MEP con Revit.",
                country="Italy",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_09_large_org_fr",
        category="large_organization",
        source_kind="documented_observation",
        candidate_id="cand:domain:groupe-elec-fr.example",
        company_name="Groupe Genie Electrique SA",
        domain="groupe-elec-fr.example",
        language="fr",
        observations=(
            _obs(
                "https://groupe-elec-fr.example/synthese-bim",
                "Entreprise Generale CVC & Genie Electrique - Grands Projets",
                "Grands projets, synthese BIM Revit CFO/CFA, CVC, appels d'offres et recrutement BIM coordinator.",
                country="France",
                email="contact@groupe-elec-fr.example",
            ),
        ),
        expected_relevant=True,
        notes="Based on Groupe Fauche / VINCI large-org benchmark patterns",
    ),
    BenchmarkFixture(
        fixture_id="bm_10_hybrid_eng_software_de",
        category="hybrid_eng_software",
        source_kind="synthetic",
        candidate_id="cand:domain:hybrid-tga-de.example",
        company_name="DigitalTGA Engineering GmbH",
        domain="hybrid-tga-de.example",
        language="de",
        observations=(
            _obs(
                "https://hybrid-tga-de.example/revit-automation",
                "TGA Planung & Revit API Automatisierung",
                "Ingenieurburo fur Gebaudeausrustung und eigene Software-Entwicklung: Revit API, Dynamo und BIM Koordination.",
                country="Germany",
                email="info@hybrid-tga-de.example",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_11_software_only_en",
        category="software_only",
        source_kind="synthetic",
        candidate_id="cand:domain:cad-reseller.example",
        company_name="CAD License Store Ltd",
        domain="cad-reseller.example",
        language="en",
        observations=(
            _obs(
                "https://cad-reseller.example/buy-revit",
                "Autodesk Gold Partner - Buy Revit License",
                "Software reseller selling Autodesk Revit licenses and subscription renewals.",
                country="United Kingdom",
            ),
        ),
        expected_relevant=False,
    ),
    BenchmarkFixture(
        fixture_id="bm_12_manufacturer_supplier_nl",
        category="manufacturer_supplier",
        source_kind="synthetic",
        candidate_id="cand:domain:prefab-nl.example",
        company_name="BetonPrefab Nederland BV",
        domain="prefab-nl.example",
        language="nl",
        observations=(
            _obs(
                "https://prefab-nl.example/revit-families",
                "Fabrikant Prefab Beton & Revit Families",
                "Fabrikant en leverancier van prefab bouwelementen met downloadbare Revit families.",
                country="Netherlands",
            ),
        ),
        expected_relevant=None,
        notes="Supplier/manufacturer: N/A for binary customer P/R; tracked separately",
    ),
    BenchmarkFixture(
        fixture_id="bm_13_relevant_no_bim_it",
        category="relevant_no_bim",
        source_kind="synthetic",
        candidate_id="cand:domain:ing-tradizionale.example",
        company_name="Ingegneria Impianti Nord Srl",
        domain="ing-tradizionale.example",
        language="it",
        observations=(
            _obs(
                "https://ing-tradizionale.example/chi-siamo",
                "Societa di Ingegneria - Progettazione Impianti",
                "Societa di ingegneria multidisciplinare: progettazione impianti meccanici, progettazione elettrica, ospedali, appalti e commesse.",
                country="Italy",
                email="info@ing-tradizionale.example",
            ),
        ),
        expected_relevant=True,
        notes="Relevant engineering consultancy lacking explicit BIM/Revit keywords",
    ),
    BenchmarkFixture(
        fixture_id="bm_14_irrelevant_mentions_bim_en",
        category="irrelevant_mentions_bim",
        source_kind="synthetic",
        candidate_id="cand:domain:bim-academy.example",
        company_name="Global BIM Academy",
        domain="bim-academy.example",
        language="en",
        observations=(
            _obs(
                "https://bim-academy.example/courses",
                "BIM Course & Revit Training Academy",
                "Corso BIM, master BIM, formazione professionale and online Revit tutorials for students.",
                country="United Kingdom",
            ),
        ),
        expected_relevant=False,
    ),
    BenchmarkFixture(
        fixture_id="bm_15_negated_bim_de",
        category="negated_bim",
        source_kind="synthetic",
        candidate_id="cand:domain:ohne-bim-de.example",
        company_name="Klassik Planungsburo GmbH",
        domain="ohne-bim-de.example",
        language="de",
        observations=(
            _obs(
                "https://ohne-bim-de.example/arbeitsweise",
                "Planungsburo ohne BIM",
                "Wir arbeiten ausschliesslich in 2D CAD, ohne BIM und kein Revit.",
                country="Germany",
            ),
        ),
        expected_relevant=False,
    ),
    BenchmarkFixture(
        fixture_id="bm_16_ambiguous_relationship_fr",
        category="ambiguous_relationship",
        source_kind="synthetic",
        candidate_id="cand:domain:bim-conseil-fr.example",
        company_name="BIM Conseil & Formation SAS",
        domain="bim-conseil-fr.example",
        language="fr",
        observations=(
            _obs(
                "https://bim-conseil-fr.example/offres",
                "Conseil BIM et Formation Professionnelle",
                "Coordination BIM, audit IFC et formazione professionale pour maitrise d'oeuvre.",
                country="France",
            ),
        ),
        expected_relevant=None,
        notes="Ambiguous partner/competitor/training overlap; N/A for binary P/R",
    ),
    BenchmarkFixture(
        fixture_id="bm_17_evidence_poor_it",
        category="evidence_poor",
        source_kind="documented_observation",
        candidate_id="cand:domain:alzati-bench.example",
        company_name="Studio Termotecnico Alzati",
        domain="alzati-bench.example",
        language="it",
        observations=(),
        expected_relevant=None,
        expected_insufficient_evidence=True,
        notes="Based on Studio Alzati title-only / empty body evidence gap",
    ),
    BenchmarkFixture(
        fixture_id="bm_18_multilingual_duplicate_ch",
        category="multilingual_duplicate",
        source_kind="mixed",
        candidate_id="cand:domain:swiss-eng-ch.example",
        company_name="Helvetia BIM AG",
        domain="swiss-eng-ch.example",
        language="mixed",
        observations=(
            _obs(
                "https://swiss-eng-ch.example/de/bim",
                "TGA Planung & BIM Koordination",
                "Ingenieurburo fur TGA, Revit BIM und IFC Koordination.",
                country="Switzerland",
            ),
            _obs(
                "https://swiss-eng-ch.example/fr/bim",
                "TGA Planung & BIM Koordination",
                "Ingenieurburo fur TGA, Revit BIM und IFC Koordination.",
                country="Switzerland",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_19_similar_name_uk",
        category="similar_name_entity_a",
        source_kind="synthetic",
        candidate_id="cand:domain:datacenterpeople.co.uk",
        company_name="DataCenter People Ltd",
        domain="datacenterpeople.co.uk",
        language="en",
        observations=(
            _obs(
                "https://datacenterpeople.co.uk/bim-mep",
                "Data Center MEP & BIM Engineering",
                "Data center MEP engineering consultancy using Revit BIM and clash detection.",
                country="United Kingdom",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_20_similar_name_fr",
        category="similar_name_entity_b",
        source_kind="synthetic",
        candidate_id="cand:domain:datacenterpeople.fr",
        company_name="DataCenter People France",
        domain="datacenterpeople.fr",
        language="fr",
        observations=(
            _obs(
                "https://datacenterpeople.fr/accueil",
                "DataCenter People France - Recrutement IT",
                "Cabinet de recrutement generaliste et ressources humaines.",
                country="France",
            ),
        ),
        expected_relevant=False,
    ),
    BenchmarkFixture(
        fixture_id="bm_21_excluded_suppressed_it",
        category="excluded_suppressed",
        source_kind="synthetic",
        candidate_id="cand:domain:dnc-studio.example",
        company_name="DNC Studio Srl",
        domain="dnc-studio.example",
        language="it",
        observations=(
            _obs(
                "https://dnc-studio.example/bim",
                "Studio BIM MEP",
                "Progettazione impianti MEP e modellazione BIM Revit.",
                country="Italy",
            ),
        ),
        expected_relevant=None,
        is_excluded_or_suppressed=True,
        notes="Excluded/DNC: score must not override exclusion/suppression",
    ),
    # Multilingual equivalence triplet (EN / DE / NL)
    BenchmarkFixture(
        fixture_id="bm_22_equiv_mep_en",
        category="multilingual_equiv_en",
        source_kind="synthetic",
        candidate_id="cand:domain:equiv-en.example",
        company_name="Equiv MEP Engineering Ltd",
        domain="equiv-en.example",
        language="en",
        observations=(
            _obs(
                "https://equiv-en.example/mep-bim",
                "MEP Engineering Consultancy & BIM",
                "MEP engineering consultancy offering Revit MEP, BIM coordination, openBIM IFC and tender support.",
                country="United Kingdom",
                email="info@equiv-en.example",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_23_equiv_mep_de",
        category="multilingual_equiv_de",
        source_kind="synthetic",
        candidate_id="cand:domain:equiv-de.example",
        company_name="Equiv TGA Ingenieure GmbH",
        domain="equiv-de.example",
        language="de",
        observations=(
            _obs(
                "https://equiv-de.example/tga-bim",
                "TGA Planung & BIM Koordination",
                "Ingenieurburo fur TGA und Gebaudetechnik mit Revit, BIM Koordination, openBIM IFC und Ausschreibung.",
                country="Germany",
                email="info@equiv-de.example",
            ),
        ),
        expected_relevant=True,
    ),
    BenchmarkFixture(
        fixture_id="bm_24_equiv_mep_nl",
        category="multilingual_equiv_nl",
        source_kind="synthetic",
        candidate_id="cand:domain:equiv-nl.example",
        company_name="Equiv Installatietechniek BV",
        domain="equiv-nl.example",
        language="nl",
        observations=(
            _obs(
                "https://equiv-nl.example/installatie-bim",
                "Installatietechniek & BIM Coordinatie",
                "Ingenieursbureau voor installatietechniek MEP met Revit, BIM coordinatie, openBIM IFC en aanbestedingen.",
                country="Netherlands",
                email="info@equiv-nl.example",
            ),
        ),
        expected_relevant=True,
    ),
)


@dataclass
class FixtureEvaluationResult:
    fixture_id: str
    category: str
    source_kind: str
    language: str
    expected_relevant: Optional[bool]
    predicted_relevant: Optional[bool]
    score: int
    fit_band: str
    is_insufficient_evidence: bool
    evidence_confidence: float
    evidence_coverage: float
    matched_concepts_count: int
    relevant_service_ids: List[str]
    outcome_label: str  # TP, FP, TN, FN, N/A


@dataclass
class BenchmarkReport:
    dataset_version: str
    total_fixtures: int
    labelled_binary_count: int
    na_count: int
    tp: int
    fp: int
    tn: int
    fn: int
    precision: Optional[float]
    recall: Optional[float]
    multilingual_equiv_scores: Dict[str, int]
    deduplication_score_delta: int
    query_plan_summary: Dict[str, Any]
    fixture_results: List[FixtureEvaluationResult]
    false_positives: List[str]
    false_negatives: List[str]
    quality_observations: List[str]


def run_discovery_strategy_benchmark(
    *,
    strategy: Optional[DiscoveryStrategyProfile] = None,
    knowledge_session: Optional[FrozenKnowledgeSession] = None,
    evidence_store: Optional[StrategicEvidenceStore] = None,
    fixtures: Sequence[BenchmarkFixture] = FROZEN_BENCHMARK_FIXTURES,
) -> BenchmarkReport:
    eff_strategy = strategy or DiscoveryStrategyProfile()
    dctx = knowledge_session.get_discovery_context(strategy_profile=eff_strategy) if knowledge_session else None

    # 1. Query Planning Benchmark across all 5 languages
    plan = build_strategy_query_plan(
        strategy=eff_strategy,
        markets=["Italy", "Germany", "France", "Netherlands", "United Kingdom"],
        languages=["it", "de", "fr", "nl", "en"],
        max_queries=20,
        dry_run=True,
        knowledge_context=dctx,
    )
    query_summary = {
        "total_queries": len(plan.queries),
        "max_queries_budget": plan.max_queries_budget,
        "deduplicated_count": plan.deduplicated_count,
        "languages": sorted({q.language for q in plan.queries}),
        "intent_groups": sorted({q.intent_group for q in plan.queries}),
        "has_unconditional_minus_software": any("-software" in q.query.lower() for q in plan.queries),
        "vocabulary_version": plan.vocabulary_version,
        "vocabulary_checksum": plan.vocabulary_checksum,
        "preview_fingerprint": plan.preview_fingerprint,
    }

    # 2. Scoring & Evidence Benchmark
    results: List[FixtureEvaluationResult] = []
    tp = fp = tn = fn = 0
    fp_ids: List[str] = []
    fn_ids: List[str] = []
    na_count = 0

    for fx in fixtures:
        rec: StrategicEvidenceRecord = score_candidate_strategically(
            candidate_id=fx.candidate_id,
            company_name=fx.company_name,
            domain=fx.domain,
            observations=list(fx.observations),
            strategy=eff_strategy,
            knowledge_context=dctx,
            knowledge_session=knowledge_session,
        )
        rec.run_id = "benchmark_02a_06"
        if evidence_store is not None:
            evidence_store.save_evaluation(rec)

        is_insuff = (
            rec.evidence_coverage <= 0.0
            or any("insufficient" in r.lower() for r in rec.selection_reasons)
        )

        if fx.expected_relevant is None:
            na_count += 1
            pred_rel = None
            outcome = "N/A"
        else:
            pred_rel = (
                rec.strategic_fit_score >= POSITIVE_RELEVANCE_SCORE_THRESHOLD
                and not is_insuff
                and not fx.is_excluded_or_suppressed
            )
            if fx.expected_relevant and pred_rel:
                tp += 1
                outcome = "TP"
            elif not fx.expected_relevant and pred_rel:
                fp += 1
                outcome = "FP"
                fp_ids.append(fx.fixture_id)
            elif not fx.expected_relevant and not pred_rel:
                tn += 1
                outcome = "TN"
            else:
                fn += 1
                outcome = "FN"
                fn_ids.append(fx.fixture_id)

        results.append(
            FixtureEvaluationResult(
                fixture_id=fx.fixture_id,
                category=fx.category,
                source_kind=fx.source_kind,
                language=fx.language,
                expected_relevant=fx.expected_relevant,
                predicted_relevant=pred_rel,
                score=rec.strategic_fit_score,
                fit_band=rec.fit_band,
                is_insufficient_evidence=is_insuff,
                evidence_confidence=rec.evidence_confidence,
                evidence_coverage=rec.evidence_coverage,
                matched_concepts_count=len(rec.matched_concepts),
                relevant_service_ids=list(rec.relevant_service_ids),
                outcome_label=outcome,
            )
        )

    precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else None
    recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else None

    # 3. Multilingual equivalence & deduplication checks
    score_by_id = {r.fixture_id: r.score for r in results}
    equiv_scores = {
        lang: score_by_id[fid]
        for lang, fid in (
            ("en", "bm_22_equiv_mep_en"),
            ("de", "bm_23_equiv_mep_de"),
            ("nl", "bm_24_equiv_mep_nl"),
        )
        if fid in score_by_id
    }

    dup_fx = next((f for f in fixtures if f.fixture_id == "bm_18_multilingual_duplicate_ch"), None)
    dedup_delta = 0
    if dup_fx is not None and len(dup_fx.observations) >= 2:
        single_rec = score_candidate_strategically(
            candidate_id=dup_fx.candidate_id,
            company_name=dup_fx.company_name,
            domain=dup_fx.domain,
            observations=[dup_fx.observations[0]],
            strategy=eff_strategy,
            knowledge_context=dctx,
            knowledge_session=knowledge_session,
        )
        dedup_delta = abs(score_by_id["bm_18_multilingual_duplicate_ch"] - single_rec.strategic_fit_score)

    obs_notes = [
        f"Binary labelled fixtures: {tp + fp + tn + fn} (TP={tp}, FP={fp}, TN={tn}, FN={fn}); N/A cohort: {na_count}.",
        f"Precision={precision}, Recall={recall} at threshold >= {POSITIVE_RELEVANCE_SCORE_THRESHOLD}.",
    ]
    if fn_ids:
        obs_notes.append(f"False negatives observed (un-tuned): {fn_ids}.")
    if fp_ids:
        obs_notes.append(f"False positives observed (un-tuned): {fp_ids}.")

    return BenchmarkReport(
        dataset_version=BENCHMARK_DATASET_VERSION,
        total_fixtures=len(fixtures),
        labelled_binary_count=tp + fp + tn + fn,
        na_count=na_count,
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        precision=precision,
        recall=recall,
        multilingual_equiv_scores=equiv_scores,
        deduplication_score_delta=dedup_delta,
        query_plan_summary=query_summary,
        fixture_results=results,
        false_positives=fp_ids,
        false_negatives=fn_ids,
        quality_observations=obs_notes,
    )
