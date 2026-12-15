"""
sales_engine/knowledge/context_coordinator.py
PHASE-02K-04: Central Knowledge Consumer Integration & Shared Context Coordinator.

Provides a single reusable coordinator for Discovery, Crawler/Page Selection,
Research, Company Qualification (PHASE-02D-02 contract), Email Policy handoff,
and Multilingual Vocabulary Extension (PHASE-02L contract).

Guarantees:
- Resolves active approved PybimKnowledgeSnapshot once per batch/execution.
- Checks freshness once per batch (never per company).
- Freezes an immutable FrozenKnowledgeContextRef & KnowledgeProvenanceEnvelope.
- Resume retains original execution snapshot while enforcing current commercial
  withdrawals and safety restrictions.
- Never silently loads unapproved 'proposed' snapshots or fabricates defaults.
- Bounded compact consumer subsets (never dumps full 62-service catalog to LLM).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field

from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from sales_engine.knowledge.accessors import (
    build_frozen_context_ref,
    get_crawler_relevance_context,
    get_discovery_knowledge_context,
    get_email_generation_context,
    get_research_evidence_context,
)
from sales_engine.knowledge.models import (
    DEFAULT_KNOWLEDGE_ID,
    ApprovalRevisionRecord,
    FrozenKnowledgeContextRef,
    PybimKnowledgeSnapshot,
    ServiceCatalogItem,
)
from sales_engine.knowledge.store import PybimKnowledgeStore
from sales_engine.knowledge.sync_service import PybimKnowledgeSyncService

FreshnessStatus = Literal[
    "fresh",
    "stale",
    "never_synced",
    "fallback_last_known_good",
    "unavailable",
    "frozen_historical",
]

CommercialState = Literal[
    "catalogued",
    "commercially_ready",
    "conditional",
    "needs_human_review",
    "withdrawn",
    "future_roadmap",
]


class KnowledgeMissingPrerequisiteError(RuntimeError):
    """Raised when no verified active approved knowledge snapshot exists."""


class KnowledgeProvenanceEnvelope(BaseModel):
    knowledge_id: str = DEFAULT_KNOWLEDGE_ID
    snapshot_id: str
    version_number: int
    approval_revision: int
    snapshot_checksum: str
    resolved_commit_sha: Optional[str] = None
    source_ref: Optional[str] = None
    freshness_status: FreshnessStatus
    relevant_service_ids: List[str] = Field(default_factory=list)
    frozen_at: str
    current_withdrawal_checked_revision: Optional[int] = None


class BoundedResearchServiceItem(BaseModel):
    service_id: str
    family_number: int
    names: Dict[str, str] = Field(default_factory=dict)
    commercial_status: str
    commercial_state: CommercialState
    approval_decision: str
    is_unconditional_offer: bool = False
    review_required: bool = False


class CrawlerKnowledgeContext(BaseModel):
    """Compact typed knowledge subset for PHASE-02B Crawler & PHASE-02C Page Selection."""

    provenance: KnowledgeProvenanceEnvelope
    relevant_service_families: List[Dict[str, Any]] = Field(default_factory=list)
    engineering_disciplines: List[str] = Field(default_factory=list)
    bim_revit_capabilities: List[str] = Field(default_factory=list)
    technologies_and_standards: Dict[str, List[str]] = Field(default_factory=dict)
    commercial_scope_restrictions: List[str] = Field(default_factory=list)
    multilingual_terminology: Dict[str, List[str]] = Field(default_factory=dict)
    roadmap_not_services: List[str] = Field(default_factory=list)
    canonical_service_urls: Dict[str, str] = Field(default_factory=dict)


class ResearchKnowledgeContext(BaseModel):
    """Bounded typed knowledge context for Research execution boundary (never full 62-service dump)."""

    provenance: KnowledgeProvenanceEnvelope
    language_policy: Dict[str, Any] = Field(default_factory=dict)
    scope_boundaries: List[str] = Field(default_factory=list)
    scan_to_bim_notice: Optional[str] = None
    standards_not_certifications: Dict[str, Any] = Field(default_factory=dict)
    bounded_relevant_services: List[BoundedResearchServiceItem] = Field(default_factory=list)
    total_catalog_services: int = 0
    withdrawn_service_ids: List[str] = Field(default_factory=list)
    roadmap_excluded: List[str] = Field(default_factory=list)
    evidence_separation_rules: Dict[str, str] = Field(
        default_factory=lambda: {
            "observed_capabilities": "Strictly grounded in crawled/verified company evidence only.",
            "service_alignment": "Potential match to pyBIM approved services; never fabricated.",
            "collaboration_hypothesis": "Analytical hypothesis (is_hypothesis=True); never proven demand.",
            "confirmed_demand": "Requires explicit external tender, RFQ, or operator-verified buyer intent.",
        }
    )


class QualificationKnowledgeInput(BaseModel):
    """Future input contract for PHASE-02D-02 Company Qualification (no algorithm implemented here)."""

    candidate_id: str
    company_identity: Dict[str, Any] = Field(default_factory=dict)
    industry: Optional[str] = None
    discovery_strategic_evidence: Optional[Dict[str, Any]] = None
    research_snapshot_evidence: Optional[Dict[str, Any]] = None
    approved_13_fields: Dict[str, Any] = Field(default_factory=dict)
    relevant_pybim_service_ids: List[str] = Field(default_factory=list)
    service_commercial_statuses: Dict[str, str] = Field(default_factory=dict)
    knowledge_provenance: KnowledgeProvenanceEnvelope


class QualificationKnowledgeOutput(BaseModel):
    """Future output contract for PHASE-02D-02 Company Qualification (independent dimensions)."""

    candidate_id: str
    company_tier: Literal["tier_1", "tier_2", "tier_3", "unknown"] = "unknown"
    company_type: Optional[str] = None
    company_scale: Optional[str] = None
    engineering_capacity: Optional[str] = None
    bim_maturity: Optional[str] = None
    strategic_relevance_score: Optional[int] = None
    commercial_compatibility: Optional[str] = None
    relevant_service_matches: List[BoundedResearchServiceItem] = Field(default_factory=list)
    priority_recommendation: Optional[Literal["A", "B", "C"]] = None
    evidence_confidence: Optional[float] = None
    evidence_coverage: Optional[float] = None
    missing_evidence: List[str] = Field(default_factory=list)
    contradictions: List[str] = Field(default_factory=list)
    knowledge_provenance: KnowledgeProvenanceEnvelope


class QualificationKnowledgeContract(BaseModel):
    """Prepared consumer contract bundle for PHASE-02D-02."""

    contract_version: str = "02d_02_contract_v1"
    implemented: bool = False
    provenance: KnowledgeProvenanceEnvelope
    approved_strategy_weights: Dict[str, int] = Field(default_factory=dict)
    allowed_company_tiers: Tuple[str, ...] = ("tier_1", "tier_2", "tier_3", "unknown")
    eligible_service_statuses: Dict[str, str] = Field(default_factory=dict)
    withdrawn_service_ids: List[str] = Field(default_factory=list)
    scope_boundaries: List[str] = Field(default_factory=list)


class MultilingualVocabularyExtensionContract(BaseModel):
    """Prepared handoff contract for PHASE-02L Multilingual Engineering Vocabulary (not yet implemented)."""

    contract_version: str = "02l_vocab_contract_v1"
    implemented: bool = False
    target_languages: Tuple[str, ...] = ("it", "en", "de", "fr", "nl")
    catalog_seed_languages: Tuple[str, ...] = ("en", "it", "de")
    provenance: KnowledgeProvenanceEnvelope
    service_family_seeds: List[Dict[str, Any]] = Field(default_factory=list)
    scope_boundaries: List[str] = Field(default_factory=list)


def _map_commercial_state(approved_status: str, approval_decision: str) -> Tuple[CommercialState, bool]:
    if approval_decision == "withdrawn":
        return "withdrawn", False
    if approved_status == "needs_human_review" or approval_decision == "review_required":
        return "needs_human_review", False
    if approved_status == "user_confirmed_ready":
        return "commercially_ready", True
    if approved_status == "user_confirmed_conditional":
        return "conditional", False
    if approved_status == "catalogued_phase1":
        return "catalogued", False
    return "needs_human_review", False


def _resolve_commit_from_ref(source_ref: Optional[str]) -> Optional[str]:
    if not source_ref or "@" not in source_ref:
        return None
    sha = source_ref.rsplit("@", 1)[-1].strip()
    return sha if sha and sha != "unknown" else None


class FrozenKnowledgeSession:
    """
    Immutable per-batch/per-execution knowledge consumer session.
    All consumers within one execution share this frozen snapshot & provenance,
    while respecting current commercial withdrawals.
    """

    def __init__(
        self,
        *,
        snapshot: PybimKnowledgeSnapshot,
        approval_revision_record: Optional[ApprovalRevisionRecord],
        current_approval_record: Optional[ApprovalRevisionRecord],
        frozen_ref: FrozenKnowledgeContextRef,
        freshness_status: FreshnessStatus,
        resolved_commit_sha: Optional[str] = None,
        strategy_profile: Optional[DiscoveryStrategyProfile] = None,
    ):
        self.snapshot = snapshot
        self.approval_revision_record = approval_revision_record
        self.current_approval_record = current_approval_record or approval_revision_record
        self.frozen_ref = frozen_ref
        self.freshness_status = freshness_status
        self.resolved_commit_sha = resolved_commit_sha or _resolve_commit_from_ref(snapshot.provenance.source_ref)
        self.strategy_profile = strategy_profile or DiscoveryStrategyProfile()

    def _effective_service_approval(self, svc: ServiceCatalogItem) -> Tuple[str, str, CommercialState, bool]:
        """
        Compute effective commercial status for a service.
        Current explicit withdrawals / review_required ALWAYS override historical frozen state
        so frozen historical knowledge cannot bypass current commercial safety restrictions.
        """
        hist_app = (
            self.approval_revision_record.service_approvals.get(svc.service_id)
            if self.approval_revision_record
            else None
        )
        curr_app = (
            self.current_approval_record.service_approvals.get(svc.service_id)
            if self.current_approval_record
            else None
        )

        if curr_app is not None and (
            curr_app.approval_decision == "withdrawn" or curr_app.approved_status == "needs_human_review"
        ):
            eff_status = curr_app.approved_status
            eff_dec = curr_app.approval_decision
        elif hist_app is not None:
            eff_status = hist_app.approved_status
            eff_dec = hist_app.approval_decision
        else:
            eff_status = svc.commercial_status
            eff_dec = "conditional" if eff_status == "user_confirmed_conditional" else (
                "review_required" if eff_status == "needs_human_review" else "approved"
            )

        state, is_uncond = _map_commercial_state(eff_status, eff_dec)
        return eff_status, eff_dec, state, is_uncond

    def get_withdrawn_service_ids(self) -> List[str]:
        withdrawn: Set[str] = set()
        for svc in self.snapshot.services:
            _, _, state, _ = self._effective_service_approval(svc)
            if state == "withdrawn":
                withdrawn.add(svc.service_id)
        if self.current_approval_record:
            for sid, app in self.current_approval_record.service_approvals.items():
                if app.approval_decision == "withdrawn":
                    withdrawn.add(sid)
        return sorted(withdrawn)

    def build_provenance(self, *, relevant_service_ids: Optional[Sequence[str]] = None) -> KnowledgeProvenanceEnvelope:
        return KnowledgeProvenanceEnvelope(
            knowledge_id=self.snapshot.knowledge_id,
            snapshot_id=self.snapshot.snapshot_id,
            version_number=self.snapshot.version_number,
            approval_revision=self.frozen_ref.approval_revision,
            snapshot_checksum=self.snapshot.snapshot_checksum,
            resolved_commit_sha=self.resolved_commit_sha,
            source_ref=self.snapshot.provenance.source_ref,
            freshness_status=self.freshness_status,
            relevant_service_ids=list(dict.fromkeys(relevant_service_ids or [])),
            frozen_at=self.frozen_ref.frozen_at,
            current_withdrawal_checked_revision=(
                self.current_approval_record.approval_revision if self.current_approval_record else None
            ),
        )

    def get_discovery_context(
        self,
        *,
        strategy_profile: Optional[DiscoveryStrategyProfile] = None,
    ) -> Dict[str, Any]:
        eff_strategy = strategy_profile or self.strategy_profile
        ctx = get_discovery_knowledge_context(
            self.snapshot,
            strategy_profile=eff_strategy,
            approval_revision=self.frozen_ref.approval_revision,
        )
        withdrawn = set(self.get_withdrawn_service_ids())
        ready_ids = []
        conditional_ids = []
        catalogued_ids = []
        for svc in self.snapshot.services:
            if svc.service_id in withdrawn:
                continue
            _, _, state, is_uncond = self._effective_service_approval(svc)
            if is_uncond:
                ready_ids.append(svc.service_id)
            elif state == "conditional":
                conditional_ids.append(svc.service_id)
            elif state == "catalogued":
                catalogued_ids.append(svc.service_id)

        ctx["provenance"] = self.build_provenance(relevant_service_ids=ready_ids[:12]).model_dump()
        ctx["freshness_status"] = self.freshness_status
        ctx["commercial_safety"] = {
            "ready_service_count": len(ready_ids),
            "conditional_service_count": len(conditional_ids),
            "catalogued_service_count": len(catalogued_ids),
            "withdrawn_service_ids": sorted(withdrawn),
            "scope_boundaries": list(self.snapshot.commercial_policy.scope_boundaries),
        }
        return ctx

    def get_crawler_context(self) -> CrawlerKnowledgeContext:
        raw = get_crawler_relevance_context(
            self.snapshot,
            approval_revision=self.frozen_ref.approval_revision,
        )
        multilingual: Dict[str, List[str]] = {"en": [], "it": [], "de": []}
        for f in self.snapshot.families:
            for lang in ("en", "it", "de"):
                nm = (f.names.get(lang) or "").strip()
                if nm and nm not in multilingual[lang]:
                    multilingual[lang].append(nm)

        disciplines = sorted({
            aud
            for svc in self.snapshot.services
            for aud in svc.audiences
            if aud
        })
        non_svc = raw.get("non_service_boundaries", {})
        return CrawlerKnowledgeContext(
            provenance=self.build_provenance(),
            relevant_service_families=list(raw.get("family_keywords", [])),
            engineering_disciplines=disciplines,
            bim_revit_capabilities=list(non_svc.get("technical_capability_keys", [])),
            technologies_and_standards={
                "technical_capabilities": list(non_svc.get("technical_capability_keys", [])),
                "standards": list(non_svc.get("standards_keys", [])),
            },
            commercial_scope_restrictions=list(self.snapshot.commercial_policy.scope_boundaries),
            multilingual_terminology=multilingual,
            roadmap_not_services=list(non_svc.get("roadmap_keys", [])),
            canonical_service_urls=dict(raw.get("canonical_service_urls", {})),
        )

    def get_research_context(
        self,
        *,
        family_numbers: Optional[Sequence[int]] = None,
        query_terms: Optional[Sequence[str]] = None,
        max_services: int = 12,
    ) -> ResearchKnowledgeContext:
        """
        Return a bounded, commercially safe subset of relevant services for Research.
        NEVER dumps the full 62-service catalog; hard-capped by max_services (<= 15).
        """
        cap = max(1, min(int(max_services), 15))
        raw = get_research_evidence_context(
            self.snapshot,
            approval_revision=self.frozen_ref.approval_revision,
        )
        fam_filter = set(int(f) for f in family_numbers) if family_numbers else None
        q_tokens = [t.strip().lower() for t in (query_terms or []) if t and t.strip()]

        candidates: List[Tuple[int, BoundedResearchServiceItem]] = []
        withdrawn_ids = self.get_withdrawn_service_ids()
        withdrawn_set = set(withdrawn_ids)

        for svc in self.snapshot.services:
            if svc.service_id in withdrawn_set:
                continue
            if fam_filter is not None and svc.family_number not in fam_filter:
                continue
            eff_status, eff_dec, state, is_uncond = self._effective_service_approval(svc)
            if state in ("withdrawn", "needs_human_review"):
                continue

            svc_names = dict(getattr(svc, "names", None) or {})
            svc_audiences = list(getattr(svc, "audiences", None) or [])
            svc_fam = int(getattr(svc, "family_number", 0) or 0)
            svc_rev = bool(getattr(svc, "review_required", False))

            score = 10 if is_uncond else (5 if state == "conditional" else 3)
            if q_tokens:
                blob = " ".join(
                    list(svc_names.values()) + svc_audiences + [svc.service_id]
                ).lower()
                hits = sum(1 for tok in q_tokens if tok in blob)
                score += hits * 20

            candidates.append(
                (
                    score,
                    BoundedResearchServiceItem(
                        service_id=svc.service_id,
                        family_number=svc_fam,
                        names=svc_names,
                        commercial_status=eff_status,
                        commercial_state=state,
                        approval_decision=eff_dec,
                        is_unconditional_offer=is_uncond,
                        review_required=svc_rev or (not is_uncond),
                    ),
                )
            )

        candidates.sort(key=lambda pair: (-pair[0], pair[1].family_number, pair[1].service_id))
        selected = [item for _, item in candidates[:cap]]
        sel_ids = [item.service_id for item in selected]

        return ResearchKnowledgeContext(
            provenance=self.build_provenance(relevant_service_ids=sel_ids),
            language_policy=dict(raw.get("language_policy", {})),
            scope_boundaries=list(raw.get("scope_boundaries", [])),
            scan_to_bim_notice=raw.get("scan_to_bim_notice"),
            standards_not_certifications=dict(raw.get("standards_context_not_certifications", {})),
            bounded_relevant_services=selected,
            total_catalog_services=len(self.snapshot.services),
            withdrawn_service_ids=withdrawn_ids,
            roadmap_excluded=list(self.snapshot.roadmap_not_services.keys())
            if isinstance(self.snapshot.roadmap_not_services, dict)
            else [],
        )

    def get_qualification_contract(self) -> QualificationKnowledgeContract:
        eligible_map: Dict[str, str] = {}
        withdrawn_ids = self.get_withdrawn_service_ids()
        withdrawn_set = set(withdrawn_ids)
        for svc in self.snapshot.services:
            if svc.service_id in withdrawn_set:
                continue
            eff_status, _, state, _ = self._effective_service_approval(svc)
            if state not in ("withdrawn", "needs_human_review"):
                eligible_map[svc.service_id] = eff_status

        return QualificationKnowledgeContract(
            provenance=self.build_provenance(relevant_service_ids=sorted(eligible_map.keys())[:12]),
            approved_strategy_weights=dict(self.strategy_profile.weights),
            eligible_service_statuses=eligible_map,
            withdrawn_service_ids=withdrawn_ids,
            scope_boundaries=list(self.snapshot.commercial_policy.scope_boundaries),
        )

    def get_email_context(self, *, market: Optional[str] = None) -> Dict[str, Any]:
        """Delegate to existing get_email_generation_context with current withdrawal safety."""
        ctx = get_email_generation_context(
            self.snapshot,
            market=market,
            approval_revision_record=self.current_approval_record,
        )
        ctx["provenance"] = self.build_provenance().model_dump()
        ctx["freshness_status"] = self.freshness_status
        return ctx

    def get_vocabulary_extension_contract(self) -> MultilingualVocabularyExtensionContract:
        return MultilingualVocabularyExtensionContract(
            provenance=self.build_provenance(),
            service_family_seeds=[
                {"family_number": f.family_number, "names": dict(f.names)}
                for f in self.snapshot.families
            ],
            scope_boundaries=list(self.snapshot.commercial_policy.scope_boundaries),
        )


class KnowledgeContextCoordinator:
    """
    Single authoritative entry point for resolving, freshness-checking (once per batch),
    and freezing approved pyBIM Knowledge Base contexts for all consumers.
    """

    def __init__(
        self,
        store: PybimKnowledgeStore,
        *,
        sync_service: Optional[PybimKnowledgeSyncService] = None,
    ):
        self.store = store
        self.sync_service = sync_service

    def start_batch_context(
        self,
        *,
        knowledge_id: str = DEFAULT_KNOWLEDGE_ID,
        strategy_profile: Optional[DiscoveryStrategyProfile] = None,
        allow_refresh: bool = False,
        explicit_refresh: bool = False,
        verify_live_website: bool = False,
        actor: str = "batch_coordinator",
    ) -> FrozenKnowledgeSession:
        """
        Resolve active approved knowledge once at batch start, check freshness once,
        and return an immutable FrozenKnowledgeSession for the entire batch.
        """
        active = self.store.get_active_snapshot(knowledge_id)
        if active is None or active.lifecycle_state != "active":
            raise KnowledgeMissingPrerequisiteError(
                f"No verified active approved knowledge snapshot exists for '{knowledge_id}'. "
                "Import and approve the pyBIM baseline before running consumers."
            )

        freshness_status: FreshnessStatus = "never_synced"
        resolved_commit_sha: Optional[str] = _resolve_commit_from_ref(active.provenance.source_ref)

        if self.sync_service is not None:
            if allow_refresh or explicit_refresh:
                sync_res = self.sync_service.synchronize(
                    knowledge_id=knowledge_id,
                    explicit_refresh=explicit_refresh,
                    verify_live_website=verify_live_website,
                    actor=actor,
                )
                if sync_res.resolved_commit_sha:
                    resolved_commit_sha = sync_res.resolved_commit_sha
                if sync_res.status in ("reused_cache", "synced_unchanged", "staged_for_review"):
                    freshness_status = "fresh"
                elif sync_res.status == "fallback_last_known_good":
                    freshness_status = "fallback_last_known_good"
                else:
                    freshness_status = "unavailable"
            else:
                bf = self.sync_service.check_batch_freshness(
                    knowledge_id=knowledge_id,
                    strategy_profile=strategy_profile,
                )
                freshness_status = bf.freshness_state

        # Re-read active snapshot (sync NEVER auto-activates proposed snapshots)
        active = self.store.get_active_snapshot(knowledge_id)
        if active is None or active.lifecycle_state != "active":
            raise KnowledgeMissingPrerequisiteError(
                f"Active approved knowledge snapshot missing for '{knowledge_id}'."
            )

        active_app = self.store.get_active_approval_revision(knowledge_id)
        eff_rev = active_app.approval_revision if active_app else active.approval_revision
        frozen_ref = build_frozen_context_ref(
            active,
            approval_revision=eff_rev,
            strategy_profile=strategy_profile,
        )

        return FrozenKnowledgeSession(
            snapshot=active,
            approval_revision_record=active_app,
            current_approval_record=active_app,
            frozen_ref=frozen_ref,
            freshness_status=freshness_status,
            resolved_commit_sha=resolved_commit_sha,
            strategy_profile=strategy_profile,
        )

    def resume_with_frozen_ref(
        self,
        frozen_ref: FrozenKnowledgeContextRef,
        *,
        strategy_profile: Optional[DiscoveryStrategyProfile] = None,
    ) -> FrozenKnowledgeSession:
        """
        Resume an existing execution retaining its original frozen knowledge snapshot,
        while STILL enforcing current commercial withdrawals and safety restrictions.
        """
        hist_snap = self.store.get_snapshot(frozen_ref.snapshot_id)
        if hist_snap is None:
            raise KnowledgeMissingPrerequisiteError(
                f"Frozen historical knowledge snapshot '{frozen_ref.snapshot_id}' not found."
            )
        if hist_snap.lifecycle_state == "proposed":
            raise KnowledgeMissingPrerequisiteError(
                f"Refusing to resume with unapproved proposed snapshot '{frozen_ref.snapshot_id}'."
            )

        hist_app = self.store.get_approval_revision(
            frozen_ref.approval_revision,
            knowledge_id=frozen_ref.knowledge_id,
        )
        curr_app = self.store.get_active_approval_revision(frozen_ref.knowledge_id)

        return FrozenKnowledgeSession(
            snapshot=hist_snap,
            approval_revision_record=hist_app,
            current_approval_record=curr_app,
            frozen_ref=frozen_ref,
            freshness_status="frozen_historical",
            resolved_commit_sha=_resolve_commit_from_ref(hist_snap.provenance.source_ref),
            strategy_profile=strategy_profile,
        )
