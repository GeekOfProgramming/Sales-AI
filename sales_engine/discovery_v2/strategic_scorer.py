"""
sales_engine/discovery_v2/strategic_scorer.py
PHASE-02A-03: Deterministic Strategic Relevance Scoring Engine.

Evaluates candidate companies from search/crawl observations using the active
DiscoveryStrategyProfile version without mutating legacy CompanyClassifier,
CRM tables, or outreach eligibility safeguards.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from sales_engine.discovery.presets import STANDARD_EXCLUSION_DOMAINS
from sales_engine.discovery_v2.strategy_profile import (
    REQUIRED_WEIGHT_DIMENSIONS,
    DiscoveryStrategyProfile,
)
from sales_engine.knowledge.vocabulary import (
    VOCABULARY_CHECKSUM,
    VOCABULARY_VERSION,
    analyze_text_with_vocabulary,
)

_DIRECTORY_DOMAINS: Tuple[str, ...] = tuple(
    list(STANDARD_EXCLUSION_DOMAINS)
    + [
        "paginegialle.it",
        "europages.",
        "kompass.com",
        "clutch.co",
        "sortlist.",
        "edilportale.com",
        "archiproducts.com",
        "crunchbase.com",
        "dnb.com",
        "reportaziende.it",
        "ufficiocamerale.it",
    ]
)

_NEGATION_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:no|senza|without|ohne|kein(?:e)?|non\s+(?:usa|usiamo|utilizza|utilizziamo|offre|offriamo))\s+(?:il\s+)?(bim|revit|dynamo|openbim|ifc|autocad\s+bim)\b", re.IGNORECASE),
    re.compile(r"\b(bim|revit|openbim)\s+(?:non\s+(?:utilizzato|supportato|richiesto)|not\s+used|assente)\b", re.IGNORECASE),
)

_RESELLER_SIGNALS: Tuple[str, ...] = (
    "software reseller",
    "rivenditore autodesk",
    "autodesk gold partner",
    "autodesk platinum partner",
    "vendita licenze",
    "rivenditore software",
    "buy revit license",
    "acquisto licenze",
)

_DIRECTORY_TEXT_SIGNALS: Tuple[str, ...] = (
    "elenco aziende",
    "company directory",
    "yellow pages",
    "pagine gialle",
    "aziende in italia",
    "trova aziende",
    "scheda azienda",
)

_TRAINING_SIGNALS: Tuple[str, ...] = (
    "corso bim",
    "master bim",
    "formazione professionale",
    "universita",
    "academy",
    "attestato bim",
)

_PROVEN_DEMAND_SIGNALS: Tuple[str, ...] = (
    "subappalto",
    "appalti",
    "gara",
    "tender",
    "outsourcing",
    "supporto bim",
    "overflow",
)

_RECRUITMENT_SIGNALS: Tuple[str, ...] = (
    "bim specialist",
    "bim coordinator",
    "bim manager",
    "lavora con noi",
    "careers",
    "ricerca personale",
)

_AUTOMATION_CAPABILITY_SIGNALS: Tuple[str, ...] = (
    "automazione",
    "revit api",
    "dynamo",
    "pyrevit",
)

_CAPACITY_SIGNALS: Tuple[str, ...] = (
    "iso 19650",
    "progetti",
    "portfolio",
    "realizzazioni",
    "case study",
    "commesse",
    "grandi opere",
    "multidisciplinare",
    "integrated design",
)


@dataclass
class StrategicObservation:
    """Normalized read-only observation from search or crawl metadata."""

    url: str = ""
    title: str = ""
    snippet: str = ""
    domain: str = ""
    country: Optional[str] = None
    city: Optional[str] = None
    contact_emails: List[str] = field(default_factory=list)
    contact_phones: List[str] = field(default_factory=list)
    is_official_site: bool = False


@dataclass
class StrategicEvidenceRecord:
    """Side-effect-free explainable strategic evaluation for a candidate."""

    candidate_id: str
    strategy_id: str
    strategy_version: int
    source_urls: List[str]
    matched_signals: List[str]
    weak_signals: List[str]
    missing_signals: List[str]
    negative_signals: List[str]
    contradictory_signals: List[str]
    dimension_points: Dict[str, int]
    strategic_fit_score: int
    fit_band: str
    evidence_confidence: float
    evidence_coverage: float
    industry_classification: str
    entity_type: str
    relationship_hypotheses: List[str]
    selection_reasons: List[str]
    run_id: Optional[str] = None
    canonical_domain: str = ""
    query_texts: List[str] = field(default_factory=list)
    intent_groups: List[str] = field(default_factory=list)
    observations_payload: List[Dict[str, Any]] = field(default_factory=list)
    exclusion_reasons: List[str] = field(default_factory=list)
    evaluated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    knowledge_provenance: Optional[Dict[str, Any]] = None
    relevant_service_ids: List[str] = field(default_factory=list)
    matched_concepts: List[Dict[str, Any]] = field(default_factory=list)
    service_commercial_states: Dict[str, str] = field(default_factory=dict)
    vocabulary_version: str = VOCABULARY_VERSION
    vocabulary_checksum: str = VOCABULARY_CHECKSUM

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _norm_text(parts: Sequence[str]) -> str:
    joined = " ".join(p for p in parts if p)
    return re.sub(r"\s+", " ", joined).strip().lower()


def _extract_negated_terms(text: str) -> Set[str]:
    negated: Set[str] = set()
    for pat in _NEGATION_PATTERNS:
        for m in pat.finditer(text):
            negated.add(m.group(1).strip().lower())
    return negated


def _term_present(text: str, term: str) -> bool:
    t = (term or "").strip().lower()
    if not t:
        return False
    # Word-boundary match for short tokens like 'bim', 'mep', 'ifc', 'cde'
    if len(t) <= 4 and t.isalnum():
        return bool(re.search(rf"\b{re.escape(t)}\b", text))
    return t in text


def _determine_fit_band(score: int, thresholds: Dict[str, Dict[str, int]]) -> str:
    for band, bounds in thresholds.items():
        if bounds["min"] <= score <= bounds["max"]:
            return band
    return "low_observed_fit"


def score_candidate_strategically(
    *,
    candidate_id: str,
    company_name: str,
    domain: str,
    observations: Sequence[StrategicObservation],
    strategy: DiscoveryStrategyProfile,
    target_markets: Optional[Sequence[str]] = None,
    knowledge_context: Optional[Dict[str, Any]] = None,
    knowledge_session: Optional[Any] = None,
) -> StrategicEvidenceRecord:
    """
    Deterministically evaluate a candidate against DiscoveryStrategyProfile.
    Zero database writes, zero network calls, zero CRM mutations.
    """
    weights = strategy.weights
    for dim in REQUIRED_WEIGHT_DIMENSIONS:
        if dim not in weights:
            raise ValueError(f"Strategy profile missing required weight dimension '{dim}'")

    clean_domain = (domain or "").strip().lower()
    urls = list(dict.fromkeys(o.url for o in observations if o.url))

    # Combine unique observation texts per URL to avoid inflating repeated snippets
    seen_texts: List[str] = []
    seen_set: Set[str] = set()
    has_official_site = any(o.is_official_site for o in observations)
    has_contact_details = any(o.contact_emails or o.contact_phones for o in observations)
    obs_countries = {o.country.strip().lower() for o in observations if o.country}

    for o in observations:
        chunk = _norm_text([o.title, o.snippet, o.url])
        if chunk and chunk not in seen_set:
            seen_set.add(chunk)
            seen_texts.append(chunk)
    full_text = _norm_text([company_name, clean_domain] + seen_texts)

    # 1. Detect negations & negative/entity signals
    contradictory = sorted(_extract_negated_terms(full_text))
    contradictory_set = set(contradictory)

    negative_signals: List[str] = []
    for neg_kw in strategy.negative_keywords:
        if _term_present(full_text, neg_kw):
            negative_signals.append(neg_kw)

    is_directory = any(agg in clean_domain for agg in _DIRECTORY_DOMAINS) or any(
        sig in full_text for sig in _DIRECTORY_TEXT_SIGNALS
    )
    has_engineering_context = any(
        eng in full_text
        for eng in (
            "societa di ingegneria",
            "studio di architettura",
            "progettazione impianti",
            "progettazione strutturale",
            "progettazione",
            "general contractor",
            "bim coordination",
            "studio termotecnico",
            "ingegneria",
            "engineering",
        )
    )
    is_pure_reseller = any(sig in full_text for sig in _RESELLER_SIGNALS) and not has_engineering_context
    is_hybrid_reseller = any(sig in full_text for sig in _RESELLER_SIGNALS) and has_engineering_context
    is_training = any(sig in full_text for sig in _TRAINING_SIGNALS) and not has_engineering_context

    if is_directory:
        entity_type = "directory"
    elif is_pure_reseller:
        entity_type = "reseller"
    elif is_hybrid_reseller:
        entity_type = "hybrid_engineering_reseller"
    elif is_training:
        entity_type = "training_or_academic"
    else:
        entity_type = "company"

    # 2. Match deduplicated industry & specialization signals (supplemented by canonical multilingual vocabulary)
    vocab_res = analyze_text_with_vocabulary(
        body_text=full_text,
        url=urls[0] if urls else "",
        knowledge_session=knowledge_session,
    )
    matched_signals: List[str] = []
    weak_signals: List[str] = []
    missing_signals: List[str] = []
    selection_reasons: List[str] = []

    industry_hits: Dict[str, List[str]] = {}
    for ind_key, cfg in strategy.icp_profiles.items():
        hits = [s for s in cfg.get("signals", []) if _term_present(full_text, s) and s.lower() not in contradictory_set]
        if hits:
            industry_hits[ind_key] = list(dict.fromkeys(hits))
            matched_signals.extend(industry_hits[ind_key])

    # Supplement multilingual discipline matches from canonical vocabulary (IT/EN/DE/FR/NL parity)
    for vm in vocab_res.matches:
        if vm.category == "engineering_discipline":
            ind_key = (
                "mep_engineering"
                if "mep" in vm.concept_id or "hvac" in vm.concept_id
                else "architecture"
                if "arch" in vm.concept_id
                else "structural_engineering"
                if "struct" in vm.concept_id
                else "infrastructure_engineering"
                if "infra" in vm.concept_id
                else "general_contractors"
            )
            bucket = industry_hits.setdefault(ind_key, [])
            if vm.matched_text not in bucket:
                bucket.append(vm.matched_text)
            if vm.matched_text not in matched_signals:
                matched_signals.append(vm.matched_text)

    partner_hits: List[str] = []
    for _pk, cfg in strategy.partner_profiles.items():
        for s in cfg.get("signals", []):
            if _term_present(full_text, s) and s.lower() not in contradictory_set and s not in partner_hits:
                partner_hits.append(s)

    bim_hits: List[str] = []
    for cat, sigs in strategy.specialization_signals.items():
        if cat == "mep_structural_arch":
            continue
        for s in sigs:
            if _term_present(full_text, s) and s.lower() not in contradictory_set and s not in bim_hits:
                bim_hits.append(s)
                if s not in matched_signals:
                    matched_signals.append(s)

    for vm in vocab_res.matches:
        if vm.category == "bim_digital_capability" and vm.matched_text not in bim_hits:
            bim_hits.append(vm.matched_text)
            if vm.matched_text not in matched_signals:
                matched_signals.append(vm.matched_text)

    demand_hits = [s for s in _PROVEN_DEMAND_SIGNALS if _term_present(full_text, s) and s.lower() not in contradictory_set]
    recruit_hits = [s for s in _RECRUITMENT_SIGNALS if _term_present(full_text, s) and s.lower() not in contradictory_set]
    auto_hits = [s for s in _AUTOMATION_CAPABILITY_SIGNALS if _term_present(full_text, s) and s.lower() not in contradictory_set]
    cap_hits = [s for s in _CAPACITY_SIGNALS if _term_present(full_text, s)]
    for vm in vocab_res.matches:
        if vm.category == "commercial_capacity" and vm.matched_text not in cap_hits:
            cap_hits.append(vm.matched_text)

    # 3. Industry Classification (kept separate from relationship hypotheses)
    industry_label_map = {
        "mep_engineering": "MEP Engineering",
        "architecture": "Architecture",
        "structural_engineering": "Structural Engineering",
        "general_contractors": "General Contractors",
        "infrastructure_engineering": "Infrastructure Engineering",
    }
    if entity_type == "directory":
        industry_classification = "Directory / Aggregator"
    elif entity_type == "reseller":
        industry_classification = "Software Reseller"
    elif entity_type == "training_or_academic":
        industry_classification = "Training / Academic"
    elif industry_hits:
        top_key = max(industry_hits, key=lambda k: len(industry_hits[k]))
        industry_classification = industry_label_map.get(top_key, "Engineering & Construction")
    elif partner_hits or bim_hits:
        industry_classification = "BIM Engineering"
    elif observations:
        industry_classification = "Unrelated"
    else:
        industry_classification = "Unknown"

    # 4. Compute proportional dimension points from strategy.weights (0..weight)
    dim_points: Dict[str, int] = {d: 0 for d in REQUIRED_WEIGHT_DIMENSIONS}

    non_commercial_entity = entity_type in ("directory", "reseller", "training_or_academic") or industry_classification == "Unrelated"

    if not non_commercial_entity:
        # A. service_industry_relevance
        w_ind = weights["service_industry_relevance"]
        total_ind_hits = sum(len(v) for v in industry_hits.values())
        if total_ind_hits >= 2:
            dim_points["service_industry_relevance"] = w_ind
        elif total_ind_hits == 1:
            dim_points["service_industry_relevance"] = round(w_ind * 0.7)
        elif partner_hits:
            dim_points["service_industry_relevance"] = round(w_ind * 0.6)
        else:
            missing_signals.append("service_industry_relevance")

        # B. bim_revit_digital_signals (single generic 'bim' keyword never gives full points)
        w_bim = weights["bim_revit_digital_signals"]
        distinct_bim = len(bim_hits)
        if distinct_bim == 0:
            missing_signals.append("bim_revit_digital_signals")
        elif distinct_bim == 1 and bim_hits[0].lower() == "bim":
            dim_points["bim_revit_digital_signals"] = round(w_bim * 0.25)
            weak_signals.append("bim (single generic keyword)")
        elif distinct_bim == 1:
            dim_points["bim_revit_digital_signals"] = round(w_bim * 0.45)
        elif distinct_bim == 2:
            dim_points["bim_revit_digital_signals"] = round(w_bim * 0.75)
        else:
            dim_points["bim_revit_digital_signals"] = w_bim

        # C. commercial_opportunity (recruitment/technical capability alone never proves outsourcing demand)
        w_opp = weights["commercial_opportunity"]
        if len(demand_hits) >= 1 and (len(demand_hits) >= 2 or recruit_hits or auto_hits):
            dim_points["commercial_opportunity"] = w_opp
        elif demand_hits:
            dim_points["commercial_opportunity"] = round(w_opp * 0.75)
        elif recruit_hits:
            dim_points["commercial_opportunity"] = round(w_opp * 0.55)
        elif auto_hits or (total_ind_hits >= 1 and distinct_bim >= 1):
            dim_points["commercial_opportunity"] = round(w_opp * 0.35)
        else:
            missing_signals.append("commercial_opportunity")

        # D. geographic_relevance (0 when weight is 0)
        w_geo = weights["geographic_relevance"]
        if w_geo > 0 and target_markets and obs_countries & {m.strip().lower() for m in target_markets}:
            dim_points["geographic_relevance"] = w_geo

        # E. project_technical_capacity
        w_cap = weights["project_technical_capacity"]
        if len(cap_hits) >= 2:
            dim_points["project_technical_capacity"] = w_cap
        elif len(cap_hits) == 1:
            dim_points["project_technical_capacity"] = round(w_cap * 0.6)
        else:
            missing_signals.append("project_technical_capacity")

        # F. business_contact_info
        w_cnt = weights["business_contact_info"]
        has_contact_page = any(
            k in u.lower() for u in urls for k in ("/contatt", "/contact", "/kontakt", "/impressum")
        )
        if has_contact_details or (has_official_site and has_contact_page):
            dim_points["business_contact_info"] = w_cnt
        elif observations and (has_official_site or (clean_domain and "." in clean_domain)):
            dim_points["business_contact_info"] = round(w_cnt * 0.6)
        else:
            missing_signals.append("business_contact_info")
    else:
        missing_signals.extend(
            ["service_industry_relevance", "bim_revit_digital_signals", "commercial_opportunity"]
        )

    total_score = max(0, min(100, sum(dim_points.values())))
    fit_band = _determine_fit_band(total_score, strategy.classification_thresholds)

    # 5. Relationship Hypotheses (non-exclusive)
    relationships: List[str] = []
    if not non_commercial_entity:
        if industry_hits:
            relationships.append("potential_customer")
        if partner_hits or (distinct_bim := len(bim_hits)) >= 2:
            if "technical_partner" not in relationships:
                relationships.append("technical_partner")
        if industry_classification == "BIM Engineering":
            if "potential_customer" not in relationships:
                relationships.append("potential_customer")
            if "potential_competitor" not in relationships:
                relationships.append("potential_competitor")
    if not relationships and non_commercial_entity:
        relationships.append("unrelated")
    elif not relationships and observations and industry_classification == "Unrelated" and any(
        o.title or o.snippet for o in observations
    ):
        relationships.append("unrelated")

    # 6. Evidence confidence & coverage (separate from strategic fit score)
    active_dims = [d for d in REQUIRED_WEIGHT_DIMENSIONS if weights[d] > 0]
    observed_active_dims = sum(1 for d in active_dims if dim_points[d] > 0)
    coverage = round(observed_active_dims / len(active_dims), 2) if active_dims else 0.0

    confidence = 0.0
    if observations:
        confidence += 0.25 if has_official_site else 0.10
        confidence += min(0.45, len(set(matched_signals)) * 0.08)
        confidence += 0.20 * coverage
        if contradictory:
            confidence = max(0.05, confidence - 0.2)
    confidence = round(min(1.0, max(0.0, confidence)), 2)

    # 7. Explainable Selection Reasons
    if entity_type != "company":
        selection_reasons.append(f"Classified as non-target entity_type='{entity_type}'")
    if industry_classification not in ("Unrelated", "Unknown"):
        selection_reasons.append(f"Industry match: {industry_classification}")
    if bim_hits:
        selection_reasons.append(f"BIM/digital signals ({len(bim_hits)}): {', '.join(bim_hits[:5])}")
    if demand_hits:
        selection_reasons.append(f"Project/outsourcing demand signals: {', '.join(demand_hits[:3])}")
    if recruit_hits:
        selection_reasons.append(f"BIM recruitment signals (not proven outsourcing): {', '.join(recruit_hits[:3])}")
    if auto_hits:
        selection_reasons.append(f"Digital automation capability: {', '.join(auto_hits[:3])}")
    if is_hybrid_reseller:
        selection_reasons.append("Hybrid engineering & reseller entity (not auto-rejected)")
    has_obs_text = bool(observations and any((o.title or "").strip() or (o.snippet or "").strip() for o in observations))
    if contradictory or vocab_res.negated_matches:
        selection_reasons.append(f"Negated/contradictory terms excluded from positive score: {', '.join(contradictory) or 'negated vocabulary match'}")
    if not has_obs_text:
        selection_reasons.append("Insufficient observed evidence (kept separate from negative fit)")
    elif total_score == 0:
        if contradictory or vocab_res.negated_matches:
            selection_reasons.append("Observed negated/contradictory evidence (kept separate from missing evidence)")
        elif negative_signals or entity_type != "company":
            selection_reasons.append("Observed negative/non-target entity signals (kept separate from missing evidence)")
        else:
            selection_reasons.append("Low observed strategic relevance (unrelated content)")

    kb_prov = None
    kb_service_ids: List[str] = []
    if isinstance(knowledge_context, dict):
        kb_prov = knowledge_context.get("provenance") or knowledge_context.get("frozen_ref")
        if isinstance(kb_prov, dict):
            kb_service_ids = list(kb_prov.get("relevant_service_ids") or [])

    matched_concepts_out: List[Dict[str, Any]] = [
        {
            "concept_id": m.concept_id,
            "category": m.category,
            "matched_text": m.matched_text,
            "detected_language": m.detected_language,
            "evidence_strength": m.evidence_strength,
            "ambiguous": m.ambiguous,
        }
        for m in vocab_res.matches
    ]
    svc_comm_states: Dict[str, str] = {}
    for ms in vocab_res.mapped_services:
        svc_comm_states[ms.service_id] = ms.commercial_state
        if ms.service_id not in kb_service_ids:
            kb_service_ids.append(ms.service_id)
    for nm in vocab_res.negated_matches:
        neg_note = f"Negated concept: {nm.concept_id} ({nm.matched_text})"
        if neg_note not in contradictory:
            contradictory.append(neg_note)
    if kb_prov is None and vocab_res.knowledge_provenance is not None:
        kb_prov = vocab_res.knowledge_provenance

    return StrategicEvidenceRecord(
        candidate_id=candidate_id,
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        source_urls=urls,
        matched_signals=list(dict.fromkeys(matched_signals)),
        weak_signals=weak_signals,
        missing_signals=list(dict.fromkeys(missing_signals)),
        negative_signals=list(dict.fromkeys(negative_signals)),
        contradictory_signals=contradictory,
        dimension_points=dim_points,
        strategic_fit_score=total_score,
        fit_band=fit_band,
        evidence_confidence=confidence,
        evidence_coverage=coverage,
        industry_classification=industry_classification,
        entity_type=entity_type,
        relationship_hypotheses=relationships,
        selection_reasons=selection_reasons,
        canonical_domain=clean_domain,
        observations_payload=[asdict(o) for o in observations],
        knowledge_provenance=kb_prov,
        relevant_service_ids=kb_service_ids,
        matched_concepts=matched_concepts_out,
        service_commercial_states=svc_comm_states,
        vocabulary_version=vocab_res.vocabulary_version,
        vocabulary_checksum=vocab_res.vocabulary_checksum,
    )


class StrategicEvidenceStore:
    """Additive, idempotent SQLite persistence for StrategicEvidenceRecord."""

    def __init__(self, db_path: Union[str, os.PathLike[str]]):
        self.db_path = os.fspath(db_path)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._get_connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS discovery_strategic_evidence (
                    run_id TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    canonical_domain TEXT NOT NULL DEFAULT '',
                    strategy_id TEXT NOT NULL,
                    strategy_version INTEGER NOT NULL,
                    query_texts_json TEXT NOT NULL DEFAULT '[]',
                    intent_groups_json TEXT NOT NULL DEFAULT '[]',
                    source_urls_json TEXT NOT NULL DEFAULT '[]',
                    observations_json TEXT NOT NULL DEFAULT '[]',
                    entity_type TEXT NOT NULL,
                    industry_classification TEXT NOT NULL,
                    relationship_hypotheses_json TEXT NOT NULL DEFAULT '[]',
                    matched_signals_json TEXT NOT NULL DEFAULT '[]',
                    weak_signals_json TEXT NOT NULL DEFAULT '[]',
                    missing_signals_json TEXT NOT NULL DEFAULT '[]',
                    contradictory_signals_json TEXT NOT NULL DEFAULT '[]',
                    negative_signals_json TEXT NOT NULL DEFAULT '[]',
                    dimension_points_json TEXT NOT NULL DEFAULT '{}',
                    strategic_fit_score INTEGER NOT NULL,
                    fit_band TEXT NOT NULL,
                    evidence_confidence REAL NOT NULL,
                    evidence_coverage REAL NOT NULL,
                    selection_reasons_json TEXT NOT NULL DEFAULT '[]',
                    exclusion_reasons_json TEXT NOT NULL DEFAULT '[]',
                    evaluated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, candidate_id)
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dse_cand ON discovery_strategic_evidence(candidate_id, evaluated_at DESC);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dse_strat ON discovery_strategic_evidence(strategy_id, strategy_version);"
            )
            # Additive idempotent provenance columns (PHASE-02K-04)
            existing_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(discovery_strategic_evidence);").fetchall()
            }
            if "knowledge_provenance_json" not in existing_cols:
                conn.execute(
                    "ALTER TABLE discovery_strategic_evidence ADD COLUMN knowledge_provenance_json TEXT;"
                )
            if "relevant_service_ids_json" not in existing_cols:
                conn.execute(
                    "ALTER TABLE discovery_strategic_evidence ADD COLUMN relevant_service_ids_json TEXT NOT NULL DEFAULT '[]';"
                )
            if "matched_concepts_json" not in existing_cols:
                conn.execute(
                    "ALTER TABLE discovery_strategic_evidence ADD COLUMN matched_concepts_json TEXT NOT NULL DEFAULT '[]';"
                )
            if "service_commercial_states_json" not in existing_cols:
                conn.execute(
                    "ALTER TABLE discovery_strategic_evidence ADD COLUMN service_commercial_states_json TEXT NOT NULL DEFAULT '{}';"
                )
            if "vocabulary_version" not in existing_cols:
                conn.execute(
                    "ALTER TABLE discovery_strategic_evidence ADD COLUMN vocabulary_version TEXT NOT NULL DEFAULT '';"
                )
            if "vocabulary_checksum" not in existing_cols:
                conn.execute(
                    "ALTER TABLE discovery_strategic_evidence ADD COLUMN vocabulary_checksum TEXT NOT NULL DEFAULT '';"
                )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> StrategicEvidenceRecord:
        return StrategicEvidenceRecord(
            run_id=row["run_id"],
            candidate_id=row["candidate_id"],
            canonical_domain=row["canonical_domain"],
            strategy_id=row["strategy_id"],
            strategy_version=int(row["strategy_version"]),
            query_texts=json.loads(row["query_texts_json"] or "[]"),
            intent_groups=json.loads(row["intent_groups_json"] or "[]"),
            source_urls=json.loads(row["source_urls_json"] or "[]"),
            observations_payload=json.loads(row["observations_json"] or "[]"),
            entity_type=row["entity_type"],
            industry_classification=row["industry_classification"],
            relationship_hypotheses=json.loads(row["relationship_hypotheses_json"] or "[]"),
            matched_signals=json.loads(row["matched_signals_json"] or "[]"),
            weak_signals=json.loads(row["weak_signals_json"] or "[]"),
            missing_signals=json.loads(row["missing_signals_json"] or "[]"),
            contradictory_signals=json.loads(row["contradictory_signals_json"] or "[]"),
            negative_signals=json.loads(row["negative_signals_json"] or "[]"),
            dimension_points=json.loads(row["dimension_points_json"] or "{}"),
            strategic_fit_score=int(row["strategic_fit_score"]),
            fit_band=row["fit_band"],
            evidence_confidence=float(row["evidence_confidence"]),
            evidence_coverage=float(row["evidence_coverage"]),
            selection_reasons=json.loads(row["selection_reasons_json"] or "[]"),
            exclusion_reasons=json.loads(row["exclusion_reasons_json"] or "[]"),
            evaluated_at=row["evaluated_at"],
            knowledge_provenance=(
                json.loads(row["knowledge_provenance_json"])
                if "knowledge_provenance_json" in row.keys() and row["knowledge_provenance_json"]
                else None
            ),
            relevant_service_ids=(
                json.loads(row["relevant_service_ids_json"] or "[]")
                if "relevant_service_ids_json" in row.keys()
                else []
            ),
            matched_concepts=(
                json.loads(row["matched_concepts_json"] or "[]")
                if "matched_concepts_json" in row.keys()
                else []
            ),
            service_commercial_states=(
                json.loads(row["service_commercial_states_json"] or "{}")
                if "service_commercial_states_json" in row.keys()
                else {}
            ),
            vocabulary_version=(
                row["vocabulary_version"] if "vocabulary_version" in row.keys() and row["vocabulary_version"] else VOCABULARY_VERSION
            ),
            vocabulary_checksum=(
                row["vocabulary_checksum"] if "vocabulary_checksum" in row.keys() and row["vocabulary_checksum"] else VOCABULARY_CHECKSUM
            ),
        )

    def save_evaluation(self, record: StrategicEvidenceRecord) -> StrategicEvidenceRecord:
        """
        Idempotently persist an evaluation for (run_id, candidate_id).
        Preserves historical runs and prevents weaker same-run writes from overwriting richer evidence.
        """
        run_id = record.run_id or "adhoc_run"
        with self._get_connection() as conn:
            existing = conn.execute(
                "SELECT * FROM discovery_strategic_evidence WHERE run_id = ? AND candidate_id = ? LIMIT 1;",
                (run_id, record.candidate_id),
            ).fetchone()
            if existing:
                old_obs_len = len(json.loads(existing["observations_json"] or "[]"))
                new_obs_len = len(record.observations_payload or [])
                if (
                    float(existing["evidence_confidence"]) > record.evidence_confidence
                    and old_obs_len >= new_obs_len
                ):
                    return self._row_to_record(existing)

            conn.execute(
                """
                INSERT INTO discovery_strategic_evidence (
                    run_id, candidate_id, canonical_domain, strategy_id, strategy_version,
                    query_texts_json, intent_groups_json, source_urls_json, observations_json,
                    entity_type, industry_classification, relationship_hypotheses_json,
                    matched_signals_json, weak_signals_json, missing_signals_json,
                    contradictory_signals_json, negative_signals_json, dimension_points_json,
                    strategic_fit_score, fit_band, evidence_confidence, evidence_coverage,
                    selection_reasons_json, exclusion_reasons_json, evaluated_at,
                    knowledge_provenance_json, relevant_service_ids_json,
                    matched_concepts_json, service_commercial_states_json,
                    vocabulary_version, vocabulary_checksum
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, candidate_id) DO UPDATE SET
                    canonical_domain = excluded.canonical_domain,
                    query_texts_json = excluded.query_texts_json,
                    intent_groups_json = excluded.intent_groups_json,
                    source_urls_json = excluded.source_urls_json,
                    observations_json = excluded.observations_json,
                    entity_type = excluded.entity_type,
                    industry_classification = excluded.industry_classification,
                    relationship_hypotheses_json = excluded.relationship_hypotheses_json,
                    matched_signals_json = excluded.matched_signals_json,
                    weak_signals_json = excluded.weak_signals_json,
                    missing_signals_json = excluded.missing_signals_json,
                    contradictory_signals_json = excluded.contradictory_signals_json,
                    negative_signals_json = excluded.negative_signals_json,
                    dimension_points_json = excluded.dimension_points_json,
                    strategic_fit_score = excluded.strategic_fit_score,
                    fit_band = excluded.fit_band,
                    evidence_confidence = excluded.evidence_confidence,
                    evidence_coverage = excluded.evidence_coverage,
                    selection_reasons_json = excluded.selection_reasons_json,
                    exclusion_reasons_json = excluded.exclusion_reasons_json,
                    evaluated_at = excluded.evaluated_at,
                    knowledge_provenance_json = excluded.knowledge_provenance_json,
                    relevant_service_ids_json = excluded.relevant_service_ids_json,
                    matched_concepts_json = excluded.matched_concepts_json,
                    service_commercial_states_json = excluded.service_commercial_states_json,
                    vocabulary_version = excluded.vocabulary_version,
                    vocabulary_checksum = excluded.vocabulary_checksum;
                """,
                (
                    run_id,
                    record.candidate_id,
                    record.canonical_domain,
                    record.strategy_id,
                    record.strategy_version,
                    json.dumps(record.query_texts, ensure_ascii=False),
                    json.dumps(record.intent_groups, ensure_ascii=False),
                    json.dumps(record.source_urls, ensure_ascii=False),
                    json.dumps(record.observations_payload, ensure_ascii=False),
                    record.entity_type,
                    record.industry_classification,
                    json.dumps(record.relationship_hypotheses, ensure_ascii=False),
                    json.dumps(record.matched_signals, ensure_ascii=False),
                    json.dumps(record.weak_signals, ensure_ascii=False),
                    json.dumps(record.missing_signals, ensure_ascii=False),
                    json.dumps(record.contradictory_signals, ensure_ascii=False),
                    json.dumps(record.negative_signals, ensure_ascii=False),
                    json.dumps(record.dimension_points, ensure_ascii=False),
                    record.strategic_fit_score,
                    record.fit_band,
                    record.evidence_confidence,
                    record.evidence_coverage,
                    json.dumps(record.selection_reasons, ensure_ascii=False),
                    json.dumps(record.exclusion_reasons, ensure_ascii=False),
                    record.evaluated_at,
                    json.dumps(record.knowledge_provenance, ensure_ascii=False)
                    if record.knowledge_provenance is not None
                    else None,
                    json.dumps(record.relevant_service_ids, ensure_ascii=False),
                    json.dumps(record.matched_concepts, ensure_ascii=False),
                    json.dumps(record.service_commercial_states, ensure_ascii=False),
                    record.vocabulary_version,
                    record.vocabulary_checksum,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM discovery_strategic_evidence WHERE run_id = ? AND candidate_id = ? LIMIT 1;",
                (run_id, record.candidate_id),
            ).fetchone()
            return self._row_to_record(saved)

    def get_evaluations_for_run(self, run_id: str) -> List[StrategicEvidenceRecord]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM discovery_strategic_evidence WHERE run_id = ? ORDER BY strategic_fit_score DESC, candidate_id ASC;",
                (run_id,),
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def get_evaluations_for_candidate(self, candidate_id: str) -> List[StrategicEvidenceRecord]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM discovery_strategic_evidence WHERE candidate_id = ? ORDER BY evaluated_at DESC, strategy_version DESC;",
                (candidate_id,),
            ).fetchall()
            return [self._row_to_record(r) for r in rows]
