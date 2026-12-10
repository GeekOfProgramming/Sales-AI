from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field

DEFAULT_KNOWLEDGE_ID = "pybim_central_knowledge"

CommercialStatus = Literal[
    "user_confirmed_ready",
    "user_confirmed_conditional",
    "technical_only_ready",
    "catalogued_phase1",
    "needs_human_review",
]

ALLOWED_COMMERCIAL_STATUSES = frozenset({
    "user_confirmed_ready",
    "user_confirmed_conditional",
    "technical_only_ready",
    "catalogued_phase1",
    "needs_human_review",
})

SnapshotLifecycleState = Literal["proposed", "approved", "active", "superseded", "rejected"]
ApprovalDecision = Literal["approved", "conditional", "review_required", "withdrawn"]
DiffChangeType = Literal["unchanged", "added", "modified", "removed"]


class SourceProvenance(BaseModel):
    source_filename: str
    source_schema: str
    source_version: str = "2.5"
    sha256_checksum: str
    imported_at: str
    source_date: str
    last_rechecked_date: str
    source_repo: str
    source_ref: str
    source_label: str = ""
    source_paths: List[str] = Field(default_factory=list)
    source_blob_sha: Dict[str, str] = Field(default_factory=dict)
    canonical_service_urls: Dict[str, str] = Field(default_factory=dict)
    scan_to_bim_notice: str = ""
    email_master_filename: Optional[str] = None
    email_master_sha256: Optional[str] = None
    email_master_version: Optional[str] = None


class ServiceFamilyRecord(BaseModel):
    family_number: int
    names: Dict[str, str] = Field(default_factory=dict)
    summary_fa: str = ""
    service_ids: List[str] = Field(default_factory=list)


class ServiceCatalogItem(BaseModel):
    service_id: str
    family_number: int
    names: Dict[str, str] = Field(default_factory=dict)
    description_fa: str = ""
    audiences: List[str] = Field(default_factory=list)
    deliverable_example_fa: str = ""
    commercial_status: CommercialStatus
    review_required: bool = False


class CrossCuttingPackageRecord(BaseModel):
    package_id: str
    names: Dict[str, str] = Field(default_factory=dict)
    status: CommercialStatus
    description_fa: str = ""
    audiences: List[str] = Field(default_factory=list)
    deliverables_fa: List[str] = Field(default_factory=list)


class BusinessIdentityRecord(BaseModel):
    brand_name: str = "pyBIM"
    base_location: str = "Padua, Italy"
    positioning_summary: str = (
        "Specialized external technical BIM team based in Padua, Italy, supporting AEC organizations "
        "through external technical delivery, reciprocal collaboration, or combined approaches."
    )
    relationship_modes: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    crm_priority_separation_rule: str = (
        "CRM Priority (GRADE-A/B/C/UNKNOWN) is commercial lead priority only and must never be "
        "conflated with Email Mode (MODE-A/B/C) or proven outsourcing demand."
    )
    email_master_reference: Dict[str, Any] = Field(default_factory=dict)


class LanguagePolicyOverlay(BaseModel):
    overlay_id: str = "owner_language_policy_2026_12_09"
    research_accept_any_language: bool = True
    research_preserve_original_language: bool = True
    research_13_field_output_follows_selected_language: bool = True
    preserve_official_identifiers: bool = True
    outbound_email_italy_language: str = "it"
    outbound_email_default_language: str = "en"
    supersedes_older_policy_note: str = (
        "Newer explicit owner instruction overrides the older IT/DE/EN Email Master rule: "
        "Italy market -> Italian; all other markets -> English."
    )

    def resolve_outbound_language(self, market: Optional[str]) -> str:
        norm = (market or "").strip().lower()
        if norm in ("it", "italy", "italia", "italien"):
            return self.outbound_email_italy_language
        return self.outbound_email_default_language


class CommercialSafetyPolicy(BaseModel):
    approval_basis: str = ""
    status_labels: Dict[str, str] = Field(default_factory=dict)
    scope_boundaries: List[str] = Field(default_factory=list)


class ServiceApprovalRecord(BaseModel):
    knowledge_id: str = DEFAULT_KNOWLEDGE_ID
    approval_revision: int
    snapshot_id: str
    service_id: str
    source_status: CommercialStatus
    approved_status: CommercialStatus
    approval_decision: ApprovalDecision
    actor: str
    reason: str = ""
    decided_at: str


class ApprovalRevisionRecord(BaseModel):
    knowledge_id: str = DEFAULT_KNOWLEDGE_ID
    approval_revision: int
    snapshot_id: str
    parent_revision: Optional[int] = None
    actor: str
    reason: str = ""
    created_at: str
    service_approvals: Dict[str, ServiceApprovalRecord] = Field(default_factory=dict)


class VersionActivationEvent(BaseModel):
    activation_id: str
    knowledge_id: str = DEFAULT_KNOWLEDGE_ID
    snapshot_id: str
    version_number: int
    approval_revision: int
    previous_snapshot_id: Optional[str] = None
    previous_approval_revision: Optional[int] = None
    activated_by: str
    activated_at: str
    reason: str = ""


class KnowledgeDiffItem(BaseModel):
    item_id: str
    change_type: DiffChangeType
    material_change: bool = False
    changed_fields: List[str] = Field(default_factory=list)
    details: Dict[str, Any] = Field(default_factory=dict)


class KnowledgeDiffReport(BaseModel):
    base_snapshot_id: str
    target_snapshot_id: str
    service_diffs: List[KnowledgeDiffItem] = Field(default_factory=list)
    package_diffs: List[KnowledgeDiffItem] = Field(default_factory=list)
    inventory_diffs: Dict[str, DiffChangeType] = Field(default_factory=dict)
    summary_counts: Dict[str, int] = Field(default_factory=dict)


class FrozenKnowledgeContextRef(BaseModel):
    knowledge_id: str
    snapshot_id: str
    version_number: int
    approval_revision: int
    discovery_strategy_id: Optional[str] = None
    discovery_strategy_version: Optional[int] = None
    frozen_at: str


class PybimKnowledgeSnapshot(BaseModel):
    knowledge_id: str = DEFAULT_KNOWLEDGE_ID
    snapshot_id: str
    version_number: int = 1
    parent_snapshot_id: Optional[str] = None
    approval_revision: int = 1
    lifecycle_state: SnapshotLifecycleState = "proposed"
    snapshot_checksum: str
    provenance: SourceProvenance
    company_identity: BusinessIdentityRecord
    language_policy: LanguagePolicyOverlay = Field(default_factory=LanguagePolicyOverlay)
    commercial_policy: CommercialSafetyPolicy
    families: List[ServiceFamilyRecord] = Field(default_factory=list)
    services: List[ServiceCatalogItem] = Field(default_factory=list)
    cross_cutting_packages: List[CrossCuttingPackageRecord] = Field(default_factory=list)
    technical_capability_inventory: List[Dict[str, Any]] | Dict[str, Any] = Field(default_factory=list)
    standards_and_research_inventory: List[Dict[str, Any]] | Dict[str, Any] = Field(default_factory=list)
    roadmap_not_services: List[Dict[str, Any]] | Dict[str, Any] = Field(default_factory=list)
    homepage_service_packages: Any = Field(default_factory=list)
    service_pages: Any = Field(default_factory=dict)
    service_page_facts: Any = Field(default_factory=dict)
    email_matching_rules: Any = Field(default_factory=dict)
    created_by: str = "system"
    created_at: str
    activated_at: Optional[str] = None
    activated_by: Optional[str] = None
