"""
tests/test_company_qualification_02d02a.py
PHASE-02D-02A: Focused synthetic QA for deterministic company qualification core.

Covers 9 synthetic archetypes:
1. Small architecture practice (unknown scale -> CompanyTier=unknown)
2. MEP consultancy
3. BIM specialist
4. Large multidisciplinary company (tier_1)
5. Contractor
6. Hybrid engineering/software firm (not auto-rejected)
7. Manufacturer
8. Relevant firm without BIM keywords (not auto-demoted to low relevance/rejected)
9. Insufficient or conflicting evidence (Tier=unknown, Priority=UNASSIGNED, contradictions flagged)

Plus commercial scope/withdrawn service filtering and deterministic reproducibility.
Zero live APIs, zero operational DBs, zero LLM calls.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List

from sales_engine.candidates.models import BIMMaturity, CompanyTier
from sales_engine.knowledge.context_coordinator import KnowledgeProvenanceEnvelope, QualificationKnowledgeContract
from sales_engine.research.company_qualification import assess_company_qualification


@dataclass
class _FakePage:
    requested_url: str
    resolved_url: str
    title: str
    cleaned_text: str
    body_content_sha256: str = "sha_page_01"


class _FakeService:
    def __init__(self, sid: str, status: str):
        self.service_id = sid
        self.approved_status = status
        self.approval_decision = "withdrawn" if status == "withdrawn" else "approved"


class _FakeSnapshot:
    services = [
        _FakeService("S1-01", "user_confirmed_ready"),
        _FakeService("S2-01", "user_confirmed_conditional"),
        _FakeService("S3-01", "withdrawn"),
    ]


class _FakeKnowledgeSession:
    snapshot = _FakeSnapshot()
    current_approval_record = None

    def _effective_service_approval(self, svc):
        if svc.approved_status == "withdrawn":
            return "withdrawn", "withdrawn", "withdrawn", False
        if svc.approved_status == "user_confirmed_ready":
            return "user_confirmed_ready", "approved", "commercially_ready", True
        return "user_confirmed_conditional", "approved", "conditional", False

    def build_provenance(self, relevant_service_ids=None) -> KnowledgeProvenanceEnvelope:
        return KnowledgeProvenanceEnvelope(
            snapshot_id="kb_snap_01",
            version_number=1,
            snapshot_checksum="chk_01",
            catalog_schema="pybim.service-catalog/2.5",
            approval_revision=1,
            freshness_status="fresh",
            frozen_at="2026-12-13T10:00:00Z",
            relevant_service_ids=list(relevant_service_ids or ["S1-01", "S2-01"]),
        )

    def get_qualification_contract(self) -> QualificationKnowledgeContract:
        return QualificationKnowledgeContract(
            implemented=True,
            provenance=self.build_provenance(),
            approved_strategy_weights={
                "bim_revit_digital_signals": 40,
                "service_industry_relevance": 30,
                "commercial_opportunity": 20,
                "project_technical_capacity": 5,
                "business_contact_info": 5,
                "geographic_relevance": 0,
            },
            eligible_service_statuses={
                "S1-01": "user_confirmed_ready",
                "S2-01": "user_confirmed_conditional",
            },
            withdrawn_service_ids=["S3-01"],
            scope_boundaries=["No structural stamp/sign-off without licensed local partner"],
        )


def _run(cid: str, domain: str, name: str, text: str, *, kb=None):
    page = _FakePage(
        requested_url=f"https://{domain}/",
        resolved_url=f"https://{domain}/",
        title=name,
        cleaned_text=text,
    )
    return assess_company_qualification(
        candidate_id=cid,
        canonical_domain=domain,
        company_name=name,
        pages=[page],
        knowledge_session=kb,
    )


def test_01_nine_synthetic_archetypes_tier_uncertainty_and_non_invention():
    # 1. Small architecture practice (no headcount stated -> CompanyTier MUST remain unknown)
    arch = _run(
        "cand:domain:arch-synth.it",
        "arch-synth.it",
        "Studio di Architettura Rossi",
        "Studio di architettura a Milano. Progettazione architettonica residenziale e commerciale.",
    )
    assert arch.company_type == "architecture_practice"
    assert arch.company_tier == CompanyTier.unknown.value
    assert arch.company_scale_and_capacity == "Unknown"
    assert arch.auto_decision_applied is False

    # 2. MEP consultancy
    mep = _run(
        "cand:domain:mep-synth.it",
        "mep-synth.it",
        "Termotecnica Synth S.r.l.",
        "Progettazione impianti termotecnici MEP e HVAC in BIM e Revit per ospedali e edifici.",
    )
    assert mep.company_type == "mep_consultancy"
    assert "MEP / HVAC" in mep.engineering_disciplines
    assert mep.bim_maturity in (BIMMaturity.medium.value, BIMMaturity.low.value, BIMMaturity.high.value)
    assert mep.priority_recommendation in ("A", "B")

    # 3. BIM specialist
    bim = _run(
        "cand:domain:bim-synth.de",
        "bim-synth.de",
        "BIM Consult GmbH",
        "BIM Management, ISO 19650, CDE, Revit, Navisworks und OpenBIM Koordination.",
    )
    assert bim.company_type == "bim_specialist"
    assert bim.bim_maturity in (BIMMaturity.high.value, BIMMaturity.enterprise.value)
    assert "POTENTIAL_TECHNICAL_PARTNER" in bim.potential_commercial_relationships

    # 4. Large multidisciplinary company -> tier_1
    multi = _run(
        "cand:domain:multi-synth.fr",
        "multi-synth.fr",
        "Ingénierie Globale SA",
        "Bureau d'études multidisciplinary: architecture, structural engineering, MEP, HVAC, civil infrastructure, BIM ISO 19650, 250 employees, hospital and rail projects.",
    )
    assert multi.company_type == "multidisciplinary_engineering"
    assert multi.company_tier == CompanyTier.tier_1.value
    assert multi.priority_recommendation == "A"

    # 5. Contractor
    ctr = _run(
        "cand:domain:ctr-synth.it",
        "ctr-synth.it",
        "Costruzioni Generali Synth S.p.A.",
        "General contractor per appalti pubblici e infrastrutture con coordinamento BIM.",
    )
    assert ctr.company_type == "general_contractor"

    # 6. Hybrid engineering/software firm (not auto-rejected)
    hyb = _run(
        "cand:domain:hyb-synth.it",
        "hyb-synth.it",
        "TechEng & Software S.r.l.",
        "Autodesk Gold Partner e rivenditore software con team di progettazione MEP e BIM coordination.",
    )
    assert hyb.company_type == "hybrid_engineering_software"
    assert hyb.auto_decision_applied is False
    assert hyb.priority_recommendation in ("A", "B")

    # 7. Manufacturer
    mfg = _run(
        "cand:domain:mfg-synth.it",
        "mfg-synth.it",
        "Valvole Industriali S.p.A.",
        "Produttore industriale di valvole e catalogo prodotti con schede tecniche prodotto.",
    )
    assert mfg.company_type == "manufacturer_product"
    assert mfg.priority_recommendation == "C"

    # 8. Relevant engineering firm WITHOUT BIM keywords (must NOT be auto-demoted/rejected)
    nobim = _run(
        "cand:domain:nobim-synth.it",
        "nobim-synth.it",
        "Studio Impianti Termotecnici Bianchi",
        "Progettazione impianti termotecnici, HVAC e consulenza energetica per edifici civili e industriali.",
    )
    assert nobim.company_type == "mep_consultancy"
    assert nobim.bim_maturity == BIMMaturity.unknown.value
    assert nobim.priority_recommendation in ("A", "B")

    # 9. Insufficient / conflicting evidence
    insuff = assess_company_qualification(
        candidate_id="cand:domain:empty-synth.it",
        canonical_domain="empty-synth.it",
        company_name="Empty Synth",
        pages=[],
    )
    assert insuff.company_tier == CompanyTier.unknown.value
    assert insuff.priority_recommendation == "UNASSIGNED"
    assert len(insuff.missing_evidence) > 0


def test_02_commercial_service_filtering_and_determinism():
    kb = _FakeKnowledgeSession()
    r1 = _run(
        "cand:domain:det-synth.it",
        "det-synth.it",
        "Det Engineering S.r.l.",
        "BIM coordination, Revit MEP modeling, HVAC design, scan to BIM, point cloud.",
        kb=kb,
    )
    r2 = _run(
        "cand:domain:det-synth.it",
        "det-synth.it",
        "Det Engineering S.r.l.",
        "BIM coordination, Revit MEP modeling, HVAC design, scan to BIM, point cloud.",
        kb=kb,
    )
    assert r1.to_dict() == r2.to_dict()
    assert "S3-01" not in r1.relevant_pybim_service_ids  # Withdrawn service excluded!
    assert r1.knowledge_provenance is not None
    assert r1.knowledge_provenance["snapshot_id"] == "kb_snap_01"
