from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from sales_engine.knowledge.models import (
    ApprovalRevisionRecord,
    FrozenKnowledgeContextRef,
    PybimKnowledgeSnapshot,
)


def _item_keys_or_ids(coll: Any) -> List[str]:
    if isinstance(coll, dict):
        return list(coll.keys())
    if isinstance(coll, list):
        return [
            str(x.get("id") or x.get("name") or idx) if isinstance(x, dict) else str(x)
            for idx, x in enumerate(coll)
        ]
    return []


def build_frozen_context_ref(
    snapshot: PybimKnowledgeSnapshot,
    *,
    approval_revision: Optional[int] = None,
    strategy_profile: Optional[DiscoveryStrategyProfile] = None,
) -> FrozenKnowledgeContextRef:
    """Build a frozen immutable version reference for mid-run consumer consistency."""
    return FrozenKnowledgeContextRef(
        knowledge_id=snapshot.knowledge_id,
        snapshot_id=snapshot.snapshot_id,
        version_number=snapshot.version_number,
        approval_revision=approval_revision if approval_revision is not None else snapshot.approval_revision,
        discovery_strategy_id=strategy_profile.strategy_id if strategy_profile else None,
        discovery_strategy_version=strategy_profile.version if strategy_profile else None,
        frozen_at=datetime.now(timezone.utc).isoformat(),
    )


def get_discovery_knowledge_context(
    snapshot: PybimKnowledgeSnapshot,
    *,
    strategy_profile: Optional[DiscoveryStrategyProfile] = None,
    approval_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Structured subset for Discovery strategy consumers.
    Uses the actual selected DiscoveryStrategyProfile rather than silently reverting
    to defaults; defaults to DiscoveryStrategyProfile() (30/40/20/0/5/5) only when omitted.
    """
    eff_strategy = strategy_profile or DiscoveryStrategyProfile()
    frozen_ref = build_frozen_context_ref(
        snapshot,
        approval_revision=approval_revision,
        strategy_profile=eff_strategy,
    )
    audiences = sorted({aud for svc in snapshot.services for aud in svc.audiences if aud})
    family_names = [
        {"family_number": f.family_number, "names": dict(f.names)}
        for f in snapshot.families
    ]
    return {
        "snapshot_id": snapshot.snapshot_id,
        "frozen_ref": frozen_ref.model_dump(),
        "strategy_id": eff_strategy.strategy_id,
        "strategy_version": eff_strategy.version,
        "approved_discovery_weights": dict(eff_strategy.weights),
        "target_audiences": audiences,
        "service_families": family_names,
        "relationship_modes": {
            k: {
                "label": v.get("label"),
                "proven_demand": bool(v.get("proven_demand", False)),
            }
            for k, v in snapshot.company_identity.relationship_modes.items()
        },
    }


def get_crawler_relevance_context(
    snapshot: PybimKnowledgeSnapshot,
    *,
    approval_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Structured subset for Crawler page relevance scoring.
    Keeps technologies, standards, and roadmap strictly distinct from commercial services.
    """
    frozen_ref = build_frozen_context_ref(snapshot, approval_revision=approval_revision)
    return {
        "snapshot_id": snapshot.snapshot_id,
        "frozen_ref": frozen_ref.model_dump(),
        "canonical_service_urls": dict(snapshot.provenance.canonical_service_urls),
        "family_keywords": [
            {
                "family_number": f.family_number,
                "en": f.names.get("en", ""),
                "it": f.names.get("it", ""),
                "de": f.names.get("de", ""),
            }
            for f in snapshot.families
        ],
        "service_count": len(snapshot.services),
        "non_service_boundaries": {
            "technical_capability_keys": _item_keys_or_ids(snapshot.technical_capability_inventory),
            "standards_keys": _item_keys_or_ids(snapshot.standards_and_research_inventory),
            "roadmap_keys": _item_keys_or_ids(snapshot.roadmap_not_services),
        },
    }


def get_research_evidence_context(
    snapshot: PybimKnowledgeSnapshot,
    *,
    approval_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Structured subset for Research evidence extraction.
    Encodes the owner-approved language policy (accept any website language, preserve
    original, output 13 fields in selected research language, preserve official IDs).
    """
    frozen_ref = build_frozen_context_ref(snapshot, approval_revision=approval_revision)
    return {
        "snapshot_id": snapshot.snapshot_id,
        "frozen_ref": frozen_ref.model_dump(),
        "language_policy": snapshot.language_policy.model_dump(),
        "scope_boundaries": list(snapshot.commercial_policy.scope_boundaries),
        "scan_to_bim_notice": snapshot.provenance.scan_to_bim_notice,
        "standards_context_not_certifications": snapshot.standards_and_research_inventory,
    }


def get_email_generation_context(
    snapshot: PybimKnowledgeSnapshot,
    *,
    market: Optional[str] = None,
    approval_revision_record: Optional[ApprovalRevisionRecord] = None,
) -> Dict[str, Any]:
    """
    Structured subset for future Phase 3 email generation (no email generation here).
    Applies the newer owner outbound language rule: Italy -> 'it', all others -> 'en'.
    Respects commercial approval overlay (withdrawn/removed/unapproved services excluded).
    """
    eff_rev = approval_revision_record.approval_revision if approval_revision_record else snapshot.approval_revision
    frozen_ref = build_frozen_context_ref(snapshot, approval_revision=eff_rev)

    eligible_services = []
    for s in snapshot.services:
        if approval_revision_record is not None:
            app = approval_revision_record.service_approvals.get(s.service_id)
            if not app or app.approval_decision == "withdrawn" or app.approved_status == "needs_human_review":
                continue
            eff_status = app.approved_status
        else:
            if s.commercial_status == "needs_human_review":
                continue
            eff_status = s.commercial_status

        eligible_services.append(
            {
                "service_id": s.service_id,
                "family_number": s.family_number,
                "names": dict(s.names),
                "commercial_status": eff_status,
                "source_status": s.commercial_status,
                "review_required": s.review_required,
            }
        )

    return {
        "snapshot_id": snapshot.snapshot_id,
        "frozen_ref": frozen_ref.model_dump(),
        "company_identity": snapshot.company_identity.model_dump(),
        "outbound_language": snapshot.language_policy.resolve_outbound_language(market),
        "language_policy_overlay_id": snapshot.language_policy.overlay_id,
        "canonical_service_urls": dict(snapshot.provenance.canonical_service_urls),
        "eligible_services": eligible_services,
        "cross_cutting_packages": [p.model_dump() for p in snapshot.cross_cutting_packages],
        "scope_boundaries": list(snapshot.commercial_policy.scope_boundaries),
        "roadmap_excluded": _item_keys_or_ids(snapshot.roadmap_not_services),
    }
