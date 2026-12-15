"""
sales_engine/research/company_qualification.py
PHASE-02D-02A: Deterministic, Evidence-Grounded Intelligent Company Qualification Core.

Reuses:
- CompanyTier, BIMMaturity (sales_engine/candidates/models.py)
- score_strategic_relevance (sales_engine/discovery_v2/strategic_scorer.py)
- DiscoveryStrategyProfile (sales_engine/discovery_v2/strategy_profile.py)
- QualificationKnowledgeContract / FrozenKnowledgeSession (sales_engine/knowledge/)
- Multilingual vocabulary v1.0.0 (IT/EN/DE/FR/NL)

Zero external translation, zero LLM calls, zero UI/DB mutations, zero auto-rejection.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sales_engine.candidates.models import BIMMaturity, CompanyTier
from sales_engine.discovery_v2.strategic_scorer import (
    StrategicEvidenceRecord,
    StrategicObservation,
    score_candidate_strategically,
)
from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from sales_engine.knowledge.vocabulary import analyze_text_with_vocabulary


_STAFF_COUNT_RE = re.compile(
    r"\b(\d{1,5})\s*(?:\+\s*)?(?:dipendenti|collaboratori|ingegneri|architetti|employees|engineers|architects|mitarbeiter|ingenieure|collaborateurs|salari[ée]s|medewerkers)\b",
    re.IGNORECASE,
)
_REVENUE_RE = re.compile(
    r"\b(?:fatturato|turnover|revenue|umsatz|chiffre\s+d['’]affaires)\s*(?:di|of|:)?\s*(?:€|eur|usd|\$)?\s*[\d.,]+\s*(?:mln|m|k|milioni|million)?\b",
    re.IGNORECASE,
)
_BIM_ENTERPRISE_RE = re.compile(
    r"\b(?:iso\s*19650|cde|common\s+data\s+environment|digital\s+twin|gemello\s+digitale|bim\s+management|bim\s+coordinator|bim\s+manager|openbim)\b",
    re.IGNORECASE,
)
_BIM_CORE_RE = re.compile(
    r"\b(?:bim|revit|navisworks|dynamo|ifc|bep|lod\s*[1-5]00|scan\s+to\s+bim|point\s+cloud|nuvola\s+di\s+punti)\b",
    re.IGNORECASE,
)
_RESELLER_RE = re.compile(
    r"\b(?:software\s+reseller|rivenditore\s+autodesk|autodesk\s+(?:gold|platinum)\s+partner|vendita\s+licenze|buy\s+revit\s+license)\b",
    re.IGNORECASE,
)
_MANUFACTURER_RE = re.compile(
    r"\b(?:manufacturer|produttore|fabbricante|produzione\s+industriale|catalogo\s+prodotti|bim\s+objects?\s+for\s+products|schede\s+tecniche\s+prodotto)\b",
    re.IGNORECASE,
)
_CONTRACTOR_RE = re.compile(
    r"\b(?:general\s+contractor|impresa\s+di\s+costruzioni|costruzioni\s+generali|bauunternehmen|entreprise\s+g[ée]n[ée]rale|appalti\s+pubblici)\b",
    re.IGNORECASE,
)
_ARCH_RE = re.compile(
    r"\b(?:studio\s+di\s+architettura|architecture\s+practice|architectural\s+design|architekturb[üu]ro|cabinet\s+d['’]architecture|progettazione\s+architettonica)\b",
    re.IGNORECASE,
)
_MEP_RE = re.compile(
    r"\b(?:mep|hvac|impianti\s+termotecnici|termofluidodinamica|impianti\s+elettrici|impianti\s+meccanici|haustechnik|g[ée]nie\s+climatique)\b",
    re.IGNORECASE,
)


@dataclass
class QualificationEvidenceItem:
    category: str  # OBSERVED_FACT | SUPPORTED_INFERENCE | COMMERCIAL_HYPOTHESIS | INSUFFICIENT_EVIDENCE | CONTRADICTORY_EVIDENCE
    claim: str
    source_url: Optional[str] = None
    excerpt: Optional[str] = None
    content_fingerprint: Optional[str] = None
    provenance: str = "website_evidence"


@dataclass
class CompanyQualificationAssessment:
    candidate_id: str
    canonical_domain: str
    company_name: str
    company_type: str
    industry_and_entity_type: str
    engineering_disciplines: List[str]
    company_tier: str  # CompanyTier value: tier_1 | tier_2 | tier_3 | unknown
    company_scale_and_capacity: str
    project_complexity: str
    bim_maturity: str  # BIMMaturity value: unknown | low | medium | high | enterprise
    revit_and_digital_capabilities: List[str]
    strategic_relevance_score: float
    strategic_fit_band: str
    strategic_dimension_points: Dict[str, float]
    potential_commercial_relationships: List[str]
    relevant_pybim_service_ids: List[str]
    relevant_service_details: List[Dict[str, Any]]
    priority_recommendation: str  # A | B | C | UNASSIGNED
    evidence_confidence: float
    evidence_coverage: float
    missing_evidence: List[str]
    contradictory_evidence: List[str]
    evidence_items: List[QualificationEvidenceItem] = field(default_factory=list)
    vocabulary_version: str = ""
    knowledge_provenance: Optional[Dict[str, Any]] = None
    auto_decision_applied: bool = False  # Always False: never auto-rejects or auto-approves

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["evidence_items"] = [asdict(it) for it in self.evidence_items]
        return d


def _classify_company_type_and_disciplines(
    combined_text: str,
    strategic_rec: StrategicEvidenceRecord,
    matched_concept_ids: Set[str],
) -> Tuple[str, List[str]]:
    has_reseller = bool(_RESELLER_RE.search(combined_text))
    has_eng_or_bim = bool(
        _MEP_RE.search(combined_text)
        or _ARCH_RE.search(combined_text)
        or _CONTRACTOR_RE.search(combined_text)
        or any(c in matched_concept_ids for c in ("ENGINEERING_SERVICES", "MEP_ENGINEERING", "STRUCTURAL_ENGINEERING", "ARCHITECTURE_DESIGN", "BIM_MODELING"))
    )
    has_mfg = bool(_MANUFACTURER_RE.search(combined_text))
    has_ctr = bool(_CONTRACTOR_RE.search(combined_text))
    has_mep = bool(_MEP_RE.search(combined_text))
    has_arch = bool(_ARCH_RE.search(combined_text))
    has_bim_core = bool(_BIM_CORE_RE.search(combined_text))

    disciplines: List[str] = []
    if has_mep or "MEP_ENGINEERING" in matched_concept_ids:
        disciplines.append("MEP / HVAC")
    if "STRUCTURAL_ENGINEERING" in matched_concept_ids or re.search(r"\b(?:strutture|structural|tragwerksplanung)\b", combined_text, re.IGNORECASE):
        disciplines.append("Structural Engineering")
    if has_arch or "ARCHITECTURE_DESIGN" in matched_concept_ids:
        disciplines.append("Architecture")
    if re.search(r"\b(?:infrastrutture|civil|bridge|tunnel|railway|road)\b", combined_text, re.IGNORECASE):
        disciplines.append("Civil / Infrastructure")
    if has_bim_core or "BIM_MODELING" in matched_concept_ids:
        disciplines.append("BIM / Digital Engineering")

    if has_reseller and has_eng_or_bim:
        ctype = "hybrid_engineering_software"
    elif has_reseller:
        ctype = "software_reseller"
    elif has_mfg and not has_eng_or_bim:
        ctype = "manufacturer_product"
    elif has_ctr:
        ctype = "general_contractor"
    elif has_bim_core and len(disciplines) == 1 and "BIM / Digital Engineering" in disciplines:
        ctype = "bim_specialist"
    elif len(disciplines) >= 3:
        ctype = "multidisciplinary_engineering"
    elif has_mep:
        ctype = "mep_consultancy"
    elif has_arch:
        ctype = "architecture_practice"
    elif has_eng_or_bim:
        ctype = "engineering_consultancy"
    else:
        ctype = "unknown"

    return ctype, disciplines


def _assess_scale_tier_and_bim_maturity(
    combined_text: str,
    company_type: str,
    disciplines: List[str],
    observations: Sequence[StrategicObservation],
) -> Tuple[str, str, str, str, List[QualificationEvidenceItem]]:
    items: List[QualificationEvidenceItem] = []

    staff_m = _STAFF_COUNT_RE.search(combined_text)
    rev_m = _REVENUE_RE.search(combined_text)
    scale_parts: List[str] = []
    staff_num: Optional[int] = None
    if staff_m:
        try:
            staff_num = int(staff_m.group(1))
            scale_parts.append(f"Observed staff mention: ~{staff_num}")
            items.append(QualificationEvidenceItem(
                category="OBSERVED_FACT",
                claim=f"Observed team/staff count mention: {staff_m.group(0)}",
                source_url=observations[0].url if observations else None,
                excerpt=staff_m.group(0),
            ))
        except ValueError:
            pass
    if rev_m:
        scale_parts.append(f"Observed turnover mention: {rev_m.group(0)}")
        items.append(QualificationEvidenceItem(
            category="OBSERVED_FACT",
            claim=f"Observed revenue mention: {rev_m.group(0)}",
            source_url=observations[0].url if observations else None,
            excerpt=rev_m.group(0),
        ))

    if staff_num is not None:
        if staff_num >= 100 or company_type == "multidisciplinary_engineering":
            tier = CompanyTier.tier_1.value
        elif staff_num >= 15:
            tier = CompanyTier.tier_2.value
        else:
            tier = CompanyTier.tier_3.value
    elif company_type == "multidisciplinary_engineering" and len(disciplines) >= 3:
        tier = CompanyTier.tier_1.value
        scale_parts.append("Multidisciplinary engineering scope (exact headcount Unknown)")
    elif company_type in ("architecture_practice", "mep_consultancy", "bim_specialist") and not scale_parts:
        # Preserve Unknown when headcount/revenue/scale evidence is absent
        tier = CompanyTier.unknown.value
        items.append(QualificationEvidenceItem(
            category="INSUFFICIENT_EVIDENCE",
            claim="Company size/headcount and turnover are not stated in saved evidence; CompanyTier kept as unknown.",
        ))
    else:
        tier = CompanyTier.unknown.value
        if not scale_parts:
            items.append(QualificationEvidenceItem(
                category="INSUFFICIENT_EVIDENCE",
                claim="Insufficient capacity/scale evidence; CompanyTier kept as unknown.",
            ))

    scale_str = "; ".join(scale_parts) if scale_parts else "Unknown"

    # Project complexity
    if re.search(r"\b(?:ospedale|hospital|aeroporto|airport|infrastruttur|rail|metro|data\s*center|industrial\s+plant)\b", combined_text, re.IGNORECASE):
        proj_complexity = "Complex / Large-Scale Infrastructure or Industrial"
    elif re.search(r"\b(?:progetti|projects|portfolio|realizzazioni|referenze|projekte)\b", combined_text, re.IGNORECASE):
        proj_complexity = "Standard Commercial / Building Projects Observed"
    else:
        proj_complexity = "Unknown"

    # BIM maturity (never invented!)
    ent_hits = _BIM_ENTERPRISE_RE.findall(combined_text)
    core_hits = _BIM_CORE_RE.findall(combined_text)
    if ent_hits and core_hits:
        bim_mat = BIMMaturity.enterprise.value if len(set(h.lower() for h in ent_hits)) >= 2 else BIMMaturity.high.value
    elif len(set(h.lower() for h in core_hits)) >= 2:
        bim_mat = BIMMaturity.medium.value
    elif core_hits:
        bim_mat = BIMMaturity.low.value
    else:
        bim_mat = BIMMaturity.unknown.value

    return tier, scale_str, proj_complexity, bim_mat, items


def assess_company_qualification(
    *,
    candidate_id: str,
    canonical_domain: str,
    company_name: str,
    pages: Optional[Sequence[Any]] = None,
    reg_record: Optional[Any] = None,
    field_reviews: Optional[Dict[str, Any]] = None,
    provider_proposals: Optional[Sequence[Dict[str, Any]]] = None,
    strategy_profile: Optional[DiscoveryStrategyProfile] = None,
    knowledge_session: Optional[Any] = None,
) -> CompanyQualificationAssessment:
    """
    Deterministic, evidence-grounded company qualification reusing StrategicRelevanceScorer,
    QualificationKnowledgeContract, CompanyTier, BIMMaturity, and multilingual vocabulary v1.0.0.
    """
    profile = strategy_profile or DiscoveryStrategyProfile()
    observations: List[StrategicObservation] = []
    evidence_items: List[QualificationEvidenceItem] = []
    text_chunks: List[str] = []

    # 1. Collect saved meaningful website evidence
    for p in (pages or []):
        url = getattr(p, "resolved_url", None) or getattr(p, "requested_url", None) or f"https://{canonical_domain}/"
        title = getattr(p, "title", None) or ""
        body = (getattr(p, "cleaned_text", None) or "").strip()
        fp = getattr(p, "body_content_sha256", None) or getattr(p, "content_sha256", None) or ""
        if not body and not title:
            continue
        snippet = f"{title} {body[:1500]}".strip()
        observations.append(StrategicObservation(
            url=url,
            title=title,
            snippet=snippet,
            domain=canonical_domain,
            is_official_site=True,
        ))
        text_chunks.append(snippet)
        evidence_items.append(QualificationEvidenceItem(
            category="OBSERVED_FACT",
            claim=f"Saved snapshot page: {title or url}",
            source_url=url,
            excerpt=body[:240] if body else title,
            content_fingerprint=fp,
            provenance="website_snapshot",
        ))

    # 2. Include reviewed 13-field record & supported provider proposals
    if reg_record is not None:
        for fn in ("business_activities", "descriptions_and_notes", "geographic_location", "legal_identity"):
            val = str(getattr(reg_record, fn, None) or "").strip()
            if val and val.lower() not in ("not found", "none", "null"):
                text_chunks.append(val)
                is_app = bool(field_reviews and fn in field_reviews)
                evidence_items.append(QualificationEvidenceItem(
                    category="OBSERVED_FACT" if is_app else "SUPPORTED_INFERENCE",
                    claim=f"Lead Register {fn}: {val[:180]}",
                    source_url=getattr(field_reviews[fn], "evidence_url", None) if is_app else None,
                    provenance="operator_approved" if is_app else "lead_register",
                ))

    for prop in (provider_proposals or []):
        if prop.get("validation_status") == "VALID":
            pv = str(prop.get("proposed_value") or "").strip()
            if pv and pv.lower() not in ("not found", "none", "null"):
                text_chunks.append(pv)
                evidence_items.append(QualificationEvidenceItem(
                    category="SUPPORTED_INFERENCE",
                    claim=f"{prop.get('provider')}/{prop.get('model')} proposal for {prop.get('field_name')}: {pv[:150]}",
                    source_url=prop.get("source_url"),
                    excerpt=prop.get("evidence_excerpt"),
                    content_fingerprint=prop.get("source_content_sha256"),
                    provenance=f"provider_proposal:{prop.get('provider')}",
                ))

    if not observations and text_chunks:
        observations.append(StrategicObservation(
            url=f"https://{canonical_domain}/",
            title=company_name,
            snippet=" ".join(text_chunks)[:2000],
            domain=canonical_domain,
            is_official_site=True,
        ))

    combined_text = "\n".join(text_chunks)
    vocab_res = analyze_text_with_vocabulary(body_text=combined_text, title=company_name)
    matched_concept_ids = {m.concept_id for m in vocab_res.matches}

    # 3. Reuse StrategicRelevanceScorer (existing 40/30/20/5/5/0 weights & bands)
    strategic_rec = score_candidate_strategically(
        candidate_id=candidate_id,
        company_name=company_name,
        domain=canonical_domain,
        observations=observations,
        strategy=profile,
        knowledge_session=knowledge_session,
    )

    # 4. Classify company type, disciplines, scale/tier, and BIM maturity
    ctype, disciplines = _classify_company_type_and_disciplines(
        combined_text, strategic_rec, matched_concept_ids
    )
    tier, scale_str, proj_complexity, bim_mat, scale_items = _assess_scale_tier_and_bim_maturity(
        combined_text, ctype, disciplines, observations
    )
    evidence_items.extend(scale_items)

    revit_digital = sorted({
        m.matched_text for m in vocab_res.matches
        if m.category in ("bim_digital", "software_tools", "standards_openbim")
    }) or sorted(set(_BIM_CORE_RE.findall(combined_text)))

    # 5. Potential commercial relationships (explicitly labeled as commercial hypotheses)
    relationships: List[str] = []
    if ctype in ("engineering_consultancy", "mep_consultancy", "architecture_practice", "multidisciplinary_engineering", "general_contractor"):
        relationships.append("POTENTIAL_OUTSOURCING_CLIENT")
    if ctype in ("bim_specialist", "hybrid_engineering_software"):
        relationships.append("POTENTIAL_TECHNICAL_PARTNER")
    if not relationships and strategic_rec.relationship_hypotheses:
        relationships.extend(strategic_rec.relationship_hypotheses)
    for rel in relationships:
        evidence_items.append(QualificationEvidenceItem(
            category="COMMERCIAL_HYPOTHESIS",
            claim=f"Potential commercial relationship: {rel}",
            provenance="qualification_hypothesis",
        ))

    # 6. Central Knowledge Catalog & Commercial Scope Filtering
    eligible_svc_ids: List[str] = []
    svc_details: List[Dict[str, Any]] = []
    kb_prov_dict: Optional[Dict[str, Any]] = None
    if knowledge_session is not None and hasattr(knowledge_session, "get_qualification_contract"):
        q_contract = knowledge_session.get_qualification_contract()
        kb_prov_dict = q_contract.provenance.model_dump()
        withdrawn_set = set(q_contract.withdrawn_service_ids)
        svc_lookup = {s.service_id: s for s in getattr(getattr(knowledge_session, "snapshot", None), "services", []) or []}
        fam_lookup = {
            f.family_number: (f.names.get("en") or f.names.get("it") or f"Family {f.family_number}")
            for f in (getattr(getattr(knowledge_session, "snapshot", None), "families", []) or [])
        }
        cand_ids = list(strategic_rec.relevant_service_ids or [])
        for sid in cand_ids:
            if sid in withdrawn_set:
                continue
            if sid in q_contract.eligible_service_statuses:
                st = q_contract.eligible_service_statuses[sid]
                s_obj = svc_lookup.get(sid)
                s_names = getattr(s_obj, "names", None) or {}
                svc_details.append({
                    "service_id": sid,
                    "service_name": (s_names.get("en") or s_names.get("it")) if s_obj else None,
                    "description": getattr(s_obj, "description_fa", "") if s_obj else "",
                    "family_name": fam_lookup.get(getattr(s_obj, "family_number", None), "") if s_obj else "",
                    "availability_status": getattr(s_obj, "commercial_status", st) if s_obj else st,
                    "approved_status": st,
                    "commercially_ready": (st == "user_confirmed_ready"),
                    "review_required": bool(getattr(s_obj, "review_required", True)) if s_obj else True,
                    "catalog_version": getattr(q_contract.provenance, "source_version", None) or getattr(q_contract.provenance, "version_number", None),
                })
                eligible_svc_ids.append(sid)
    else:
        for sid in (strategic_rec.relevant_service_ids or []):
            eligible_svc_ids.append(sid)
            svc_details.append({
                "service_id": sid,
                "approved_status": strategic_rec.service_commercial_states.get(sid, "catalogued"),
                "commercially_ready": False,
            })

    # 7. Priority recommendation (distinct from CompanyTier and strategic_relevance!)
    # Absence of BIM keywords in a relevant engineering/architecture/MEP firm does NOT force low priority/rejection.
    is_relevant_aec = ctype in (
        "engineering_consultancy", "mep_consultancy", "architecture_practice",
        "multidisciplinary_engineering", "bim_specialist", "general_contractor",
        "hybrid_engineering_software",
    )
    if strategic_rec.contradictory_signals or not combined_text.strip():
        priority_rec = "UNASSIGNED"
    elif strategic_rec.strategic_fit_score >= 65.0 or (is_relevant_aec and len(disciplines) >= 2 and strategic_rec.strategic_fit_score >= 40.0):
        priority_rec = "A"
    elif is_relevant_aec or strategic_rec.strategic_fit_score >= 30.0:
        priority_rec = "B"
    elif ctype in ("software_reseller", "manufacturer_product"):
        priority_rec = "C"
    else:
        priority_rec = "UNASSIGNED"

    missing_ev = list(strategic_rec.missing_signals or [])
    if scale_str == "Unknown":
        missing_ev.append("company_scale_and_headcount")
    if bim_mat == BIMMaturity.unknown.value and is_relevant_aec:
        missing_ev.append("bim_maturity_evidence")

    return CompanyQualificationAssessment(
        candidate_id=candidate_id,
        canonical_domain=canonical_domain,
        company_name=company_name,
        company_type=ctype,
        industry_and_entity_type=f"{strategic_rec.industry_classification} / {strategic_rec.entity_type}",
        engineering_disciplines=disciplines,
        company_tier=tier,
        company_scale_and_capacity=scale_str,
        project_complexity=proj_complexity,
        bim_maturity=bim_mat,
        revit_and_digital_capabilities=revit_digital,
        strategic_relevance_score=strategic_rec.strategic_fit_score,
        strategic_fit_band=strategic_rec.fit_band,
        strategic_dimension_points=dict(strategic_rec.dimension_points),
        potential_commercial_relationships=relationships,
        relevant_pybim_service_ids=eligible_svc_ids,
        relevant_service_details=svc_details,
        priority_recommendation=priority_rec,
        evidence_confidence=strategic_rec.evidence_confidence,
        evidence_coverage=strategic_rec.evidence_coverage,
        missing_evidence=list(dict.fromkeys(missing_ev)),
        contradictory_evidence=list(strategic_rec.contradictory_signals or []),
        evidence_items=evidence_items,
        vocabulary_version=vocab_res.vocabulary_version,
        knowledge_provenance=kb_prov_dict,
        auto_decision_applied=False,
    )


def evaluate_and_persist_company_qualification(
    *,
    candidate_id: str,
    cand_store: Any,
    reg_store: Any,
    snap_store: Any,
    actor_id: str = "system",
    knowledge_session: Optional[Any] = None,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """
    Runtime integration for PHASE-02D-02B:
    - Uses DomainMigrationStore to exclude rejected-domain snapshots.
    - Uses saved eligible website pages, reviewed 13-field records, and VALID provider proposals
      (excluding QUARANTINED / unsupported AI claims).
    - Zero LLM calls, zero approved-field overwrites, zero outreach status changes.
    """
    import hashlib
    import json
    from sales_engine.research.domain_migration import DomainMigrationStore

    cand = cand_store.get_by_id(candidate_id)
    if not cand:
        return False, "Candidate not found.", None

    cdom = getattr(cand, "company_domain", None) or getattr(cand, "domain", None) or ""
    dm_store = DomainMigrationStore(cand_store.db_path)
    auth_domain = dm_store.get_authorized_crawl_domain(candidate_id, cdom) or cdom

    # Load compatible snapshot only (never rejected-domain snapshots!)
    snap = None
    if snap_store is not None and snap_store.db_path.exists():
        snap = snap_store.get_latest_snapshot(candidate_id)
        if snap and not dm_store.is_snapshot_domain_compatible(candidate_id, snap.canonical_domain, cdom):
            snap = snap_store.get_latest_snapshot_for_domain(candidate_id, auth_domain)

    pages = list(getattr(snap, "pages", None) or []) if snap else []
    eligible_pages = [
        p for p in pages
        if getattr(p, "retrieval_status", "") == "FETCH_SUCCESS"
        and (getattr(p, "cleaned_text", None) or "").strip()
    ]

    reg_record = reg_store.get_record(candidate_id) if reg_store else None
    field_reviews = reg_store.get_field_reviews(candidate_id) if reg_store else {}
    valid_reviews = {}
    if reg_record and field_reviews:
        for fn, rev in field_reviews.items():
            if getattr(rev, "review_state", "") in ("OPERATOR_APPROVED", "OPERATOR_CORRECTED"):
                valid_reviews[fn] = rev

    proposals: List[Dict[str, Any]] = []
    if snap and hasattr(snap_store, "list_provider_field_proposals"):
        proposals = [
            p for p in snap_store.list_provider_field_proposals(candidate_id, snap.snapshot_id)
            if p.get("validation_status") == "VALID"
        ]

    profile = DiscoveryStrategyProfile()
    assessment = assess_company_qualification(
        candidate_id=candidate_id,
        canonical_domain=auth_domain,
        company_name=getattr(cand, "company_name", None) or auth_domain or candidate_id,
        pages=eligible_pages,
        reg_record=reg_record,
        field_reviews=valid_reviews,
        provider_proposals=proposals,
        strategy_profile=profile,
        knowledge_session=knowledge_session,
    )
    ass_dict = assessment.to_dict()

    fp_payload = {
        "snapshot_id": getattr(snap, "snapshot_id", None) if snap else None,
        "snapshot_checksum": getattr(snap, "content_checksum", None) if snap else None,
        "canonical_domain": auth_domain,
        "reg_updated_at": getattr(reg_record, "updated_at", None) if reg_record else None,
        "review_checksums": {fn: getattr(r, "value_checksum", "") for fn, r in sorted(valid_reviews.items())},
        "proposal_ids": sorted(p.get("proposal_id", "") for p in proposals),
    }
    ev_fp = hashlib.sha256(json.dumps(fp_payload, sort_keys=True).encode("utf-8")).hexdigest()[:32]
    kb_ver = (assessment.knowledge_provenance or {}).get("snapshot_id") or "default"
    strat_ver = f"{profile.strategy_id}:{profile.version}"

    saved = snap_store.save_qualification_assessment(
        candidate_id=candidate_id,
        snapshot_id=getattr(snap, "snapshot_id", None) if snap else None,
        snapshot_checksum=getattr(snap, "content_checksum", None) if snap else None,
        canonical_domain=auth_domain,
        evidence_fingerprint=ev_fp,
        knowledge_version=kb_ver,
        strategy_version=strat_ver,
        vocabulary_version=assessment.vocabulary_version,
        assessment_dict=ass_dict,
        evaluated_by=actor_id,
        operator_review_status="OPERATOR_REVIEWED" if (reg_record and getattr(reg_record, "verification_status", "") in ("OPERATOR_REVIEWED", "VERIFIED")) else "UNREVIEWED",
    )
    return True, f"Company qualification evaluated ({saved['assessment_status']}, v{saved['assessment_version']}).", saved
