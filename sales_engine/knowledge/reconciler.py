from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Set, Tuple

from pydantic import BaseModel, Field

from sales_engine.knowledge.diff import diff_knowledge_snapshots
from sales_engine.knowledge.github_connector import GitHubSyncResult
from sales_engine.knowledge.models import (
    ApprovalRevisionRecord,
    KnowledgeDiffReport,
    PybimKnowledgeSnapshot,
    ServiceCatalogItem,
)
from sales_engine.knowledge.website_verifier import LiveWebsiteVerificationReport

ReconciliationClassification = Literal[
    "unchanged",
    "non_material_editorial_change",
    "material_service_change",
    "added_service",
    "confirmed_removed_service",
    "translation_discrepancy",
    "repo_live_divergence",
    "incomplete_or_unverified_source",
]


class ServiceReconciliationEntry(BaseModel):
    service_id: str
    classification: ReconciliationClassification
    # Three strictly independent dimensions:
    editorial_status: Literal["present", "modified_non_material", "modified_material", "added", "removed", "unverified"]
    live_publication_status: Literal["observed_live", "not_observed_live", "partial_live", "unverified"]
    commercial_status: str
    approval_decision: str
    review_required: bool = False
    observed_locales: List[str] = Field(default_factory=list)
    notes: List[str] = Field(default_factory=list)


class AmbiguousRenameCandidate(BaseModel):
    unmatched_key: str
    localized_titles: Dict[str, str] = Field(default_factory=dict)
    possible_existing_service_ids: List[str] = Field(default_factory=list)
    reason: str


class KnowledgeReconciliationReport(BaseModel):
    reconciled_at: str
    active_snapshot_id: str
    active_approval_revision: int
    github_status: str
    resolved_commit_sha: Optional[str] = None
    website_status: str
    overall_classification: ReconciliationClassification
    requires_human_review: bool = False
    safe_to_stage_snapshot: bool = False
    material_changes_detected: bool = False
    service_entries: List[ServiceReconciliationEntry] = Field(default_factory=list)
    ambiguous_renames: List[AmbiguousRenameCandidate] = Field(default_factory=list)
    source_conflicts: List[str] = Field(default_factory=list)
    diff_report: Optional[KnowledgeDiffReport] = None
    summary_counts: Dict[str, int] = Field(default_factory=dict)


def _norm(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def _extract_repo_service_map(github_result: GitHubSyncResult) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Extract normalized service entries from safely parsed GitHub artifacts.
    Supports structured `servicesPageData.js` (list or dict of services with explicit `service_id` or `id`)
    and localized `about.json` / `home.json` without ever inventing or merging IDs by title similarity.
    Returns (known_id_map, unmatched_entries).
    """
    by_id: Dict[str, Dict[str, Any]] = {}
    unmatched: List[Dict[str, Any]] = []

    spd = github_result.artifacts.get("lib/data/servicesPageData.js")
    if spd and spd.parsed_data and isinstance(spd.parsed_data, dict):
        for val in spd.parsed_data.values():
            items: List[Any] = []
            if isinstance(val, list):
                items = val
            elif isinstance(val, dict):
                if isinstance(val.get("services"), list):
                    items = val["services"]
                elif isinstance(val.get("families"), list):
                    for fam in val["families"]:
                        if isinstance(fam, dict) and isinstance(fam.get("items"), list):
                            items.extend(fam["items"])
                else:
                    # Check if dict maps service_id -> obj
                    for k, v in val.items():
                        if isinstance(v, dict) and ("names" in v or "en" in v or "title" in v):
                            entry = dict(v)
                            entry.setdefault("service_id", k)
                            items.append(entry)
            for item in items:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("service_id") or item.get("id") or "").strip()
                names = dict(item.get("names") or {})
                for loc in ("en", "it", "de", "fa"):
                    if loc not in names and isinstance(item.get(loc), str):
                        names[loc] = item[loc]
                if not names and isinstance(item.get("title"), str):
                    names["en"] = item["title"]
                if sid:
                    by_id[sid] = {
                        "service_id": sid,
                        "family_number": item.get("family_number"),
                        "names": names,
                        "description_fa": item.get("description_fa") or item.get("description") or "",
                        "editorial_note": item.get("editorial_note") or "",
                        "deliverable_example_fa": item.get("deliverable_example_fa") or item.get("deliverable") or "",
                        "audiences": list(item.get("audiences") or []),
                        "scope_changed": bool(item.get("scope_changed", False)),
                    }
                else:
                    unmatched.append({"names": names, "raw": item})
    return by_id, unmatched


def _service_observed_live(
    svc: ServiceCatalogItem,
    website_report: Optional[LiveWebsiteVerificationReport],
) -> Tuple[Literal["observed_live", "not_observed_live", "partial_live", "unverified"], List[str]]:
    if website_report is None or website_report.overall_status == "unavailable":
        return "unverified", []

    observed_locales: List[str] = []
    verified_locales: List[str] = []
    for lang, rec in website_report.pages.items():
        if rec.retrieval_status not in ("verified", "not_modified"):
            continue
        verified_locales.append(lang)
        claims_norm = [_norm(c) for c in rec.observed_service_claims]
        loc_name = _norm(svc.names.get(lang, "") or svc.names.get("en", ""))
        if loc_name and any(loc_name in c or c in loc_name for c in claims_norm if len(c) >= 4):
            observed_locales.append(lang)

    if not verified_locales:
        return "unverified", []
    if len(observed_locales) == len(verified_locales) and website_report.overall_status == "complete":
        return "observed_live", sorted(observed_locales)
    if observed_locales:
        return "partial_live", sorted(observed_locales)
    if website_report.overall_status == "complete":
        return "not_observed_live", []
    return "unverified", []


def build_proposed_snapshot_from_reconciliation(
    active_snapshot: PybimKnowledgeSnapshot,
    github_result: GitHubSyncResult,
    reconciliation: KnowledgeReconciliationReport,
    *,
    actor: str = "knowledge_sync",
) -> PybimKnowledgeSnapshot:
    """
    Construct a staged 'proposed' PybimKnowledgeSnapshot from complete GitHub evidence.
    NEVER promotes commercial status; preserves all scope boundaries and non-service
    inventories; new or materially changed services are marked commercial_status='needs_human_review'
    and review_required=True.
    """
    repo_by_id, _ = _extract_repo_service_map(github_result)
    now_iso = datetime.now(timezone.utc).isoformat()
    entry_map = {e.service_id: e for e in reconciliation.service_entries}

    new_services: List[ServiceCatalogItem] = []
    for svc in active_snapshot.services:
        ent = entry_map.get(svc.service_id)
        if ent and ent.classification == "confirmed_removed_service":
            # Confirmed removal drops service from target snapshot so approval revision marks it 'withdrawn'
            continue
        r_item = repo_by_id.get(svc.service_id)
        if r_item and ent and ent.classification in ("material_service_change", "non_material_editorial_change", "translation_discrepancy"):
            merged_names = dict(svc.names)
            for k, v in (r_item.get("names") or {}).items():
                if v:
                    merged_names[k] = v
            is_material = ent.classification == "material_service_change"
            new_services.append(
                svc.model_copy(
                    update={
                        "names": merged_names,
                        "description_fa": r_item.get("description_fa") or svc.description_fa,
                        "deliverable_example_fa": r_item.get("deliverable_example_fa") or svc.deliverable_example_fa,
                        "audiences": r_item.get("audiences") or svc.audiences,
                        # NEVER auto-promote commercial_status! Material change -> needs_human_review
                        "commercial_status": "needs_human_review" if is_material else svc.commercial_status,
                        "review_required": True if is_material else svc.review_required,
                    }
                )
            )
        else:
            new_services.append(svc.model_copy(deep=True))

    # Added services -> strictly needs_human_review, never ready
    existing_ids = {s.service_id for s in active_snapshot.services}
    for sid, r_item in sorted(repo_by_id.items()):
        if sid in existing_ids:
            continue
        fam_num = int(r_item.get("family_number") or 1)
        new_services.append(
            ServiceCatalogItem(
                service_id=sid,
                family_number=fam_num,
                names=dict(r_item.get("names") or {"en": sid}),
                description_fa=str(r_item.get("description_fa") or ""),
                audiences=list(r_item.get("audiences") or []),
                deliverable_example_fa=str(r_item.get("deliverable_example_fa") or ""),
                commercial_status="needs_human_review",
                review_required=True,
            )
        )

    blob_shas = {
        p: a.blob_sha
        for p, a in github_result.artifacts.items()
        if a.blob_sha
    }
    new_prov = active_snapshot.provenance.model_copy(
        update={
            "imported_at": now_iso,
            "last_rechecked_date": now_iso[:10],
            "source_repo": github_result.repo,
            "source_ref": f"{github_result.requested_ref}@{github_result.resolved_commit_sha or 'unknown'}",
            "source_paths": sorted(github_result.artifacts.keys()),
            "source_blob_sha": blob_shas,
        }
    )

    payload_for_hash = {
        "commit": github_result.resolved_commit_sha,
        "fingerprint": github_result.source_fingerprint,
        "services": [s.model_dump() for s in new_services],
        "overlay": active_snapshot.language_policy.overlay_id,
    }
    snap_checksum = hashlib.sha256(
        json.dumps(payload_for_hash, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    return active_snapshot.model_copy(
        update={
            "snapshot_id": f"pybim_kb_{snap_checksum[:12]}",
            "parent_snapshot_id": active_snapshot.snapshot_id,
            "lifecycle_state": "proposed",
            "snapshot_checksum": snap_checksum,
            "provenance": new_prov,
            "services": new_services,
            "created_by": actor,
            "created_at": now_iso,
            "activated_at": None,
            "activated_by": None,
        }
    )


def reconcile_knowledge_sources(
    active_snapshot: PybimKnowledgeSnapshot,
    *,
    github_result: GitHubSyncResult,
    website_report: Optional[LiveWebsiteVerificationReport] = None,
    active_approval: Optional[ApprovalRevisionRecord] = None,
) -> KnowledgeReconciliationReport:
    """
    Reconcile GitHub editorial source and live website publication against the active
    approved Knowledge Base while keeping Editorial, Live Publication, and Commercial
    Approval strictly independent.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    github_complete = github_result.status == "complete"
    website_status = website_report.overall_status if website_report else "unavailable"

    repo_by_id, unmatched_repo = _extract_repo_service_map(github_result)
    repo_has_catalog = bool(repo_by_id)
    existing_by_id = {s.service_id: s for s in active_snapshot.services}

    entries: List[ServiceReconciliationEntry] = []
    ambiguous_renames: List[AmbiguousRenameCandidate] = []
    source_conflicts: List[str] = []
    counts: Dict[str, int] = {}

    def _bump(cls_name: str) -> None:
        counts[cls_name] = counts.get(cls_name, 0) + 1

    # Flag unmatched repo items without inferring identity solely from title similarity
    for idx, u_item in enumerate(unmatched_repo, 1):
        u_names = u_item.get("names") or {}
        u_tokens = set(_norm(" ".join(str(v) for v in u_names.values())).split())
        possible: List[str] = []
        for sid, esvc in existing_by_id.items():
            e_tokens = set(_norm(" ".join(esvc.names.values())).split())
            if u_tokens and len(u_tokens & e_tokens) >= 2:
                possible.append(sid)
        ambiguous_renames.append(
            AmbiguousRenameCandidate(
                unmatched_key=f"unmatched_{idx}",
                localized_titles={k: str(v) for k, v in u_names.items()},
                possible_existing_service_ids=sorted(possible),
                reason="Missing stable service_id; refusing automatic title-based merge.",
            )
        )

    for svc in active_snapshot.services:
        sid = svc.service_id
        app_rec = active_approval.service_approvals.get(sid) if active_approval else None
        comm_status = app_rec.approved_status if app_rec else svc.commercial_status
        app_dec = app_rec.approval_decision if app_rec else ("conditional" if comm_status == "user_confirmed_conditional" else "approved")

        live_st, obs_locs = _service_observed_live(svc, website_report)

        if not github_complete:
            cls: ReconciliationClassification = "incomplete_or_unverified_source"
            ed_st = "unverified"
            notes = ["Incomplete or unavailable GitHub retrieval; approved service preserved without modification."]
            review_req = False
        elif not repo_has_catalog:
            # Complete retrieval of non-catalog editorial files (e.g. about/home/seo only)
            cls = "unchanged" if live_st in ("observed_live", "partial_live", "unverified") else "repo_live_divergence"
            ed_st = "present"
            notes = ["No explicit service catalog overrides in repository artifacts."]
            review_req = cls == "repo_live_divergence"
        elif sid not in repo_by_id:
            # Present in baseline, absent from complete repo catalog -> confirmed removal only if complete!
            cls = "confirmed_removed_service"
            ed_st = "removed"
            notes = ["Absent from complete editorial repository catalog; requires operator withdrawal review."]
            review_req = True
            if live_st == "observed_live":
                source_conflicts.append(f"{sid}: removed in repository but still observed live on website.")
        else:
            r_item = repo_by_id[sid]
            r_names = r_item.get("names") or {}
            base_names = svc.names

            # Detect translation discrepancy (e.g. one locale changed/missing while others unchanged)
            changed_locs = [
                loc for loc in ("en", "it", "de")
                if loc in r_names and _norm(str(r_names[loc])) != _norm(str(base_names.get(loc, "")))
            ]
            desc_changed = bool(r_item.get("description_fa")) and _norm(r_item["description_fa"]) != _norm(svc.description_fa)
            deliv_changed = bool(r_item.get("deliverable_example_fa")) and _norm(r_item["deliverable_example_fa"]) != _norm(svc.deliverable_example_fa)
            aud_changed = bool(r_item.get("audiences")) and sorted(r_item["audiences"]) != sorted(svc.audiences)
            fam_changed = r_item.get("family_number") is not None and int(r_item["family_number"]) != svc.family_number
            scope_changed = bool(r_item.get("scope_changed")) or desc_changed or deliv_changed or aud_changed or fam_changed
            editorial_note_only = bool(r_item.get("editorial_note")) and not scope_changed and not changed_locs

            if scope_changed:
                cls = "material_service_change"
                ed_st = "modified_material"
                notes = ["Material scope/deliverable/audience/family change detected; requires human review."]
                review_req = True
            elif changed_locs and len(changed_locs) < len([l for l in ("en", "it", "de") if l in base_names]):
                cls = "translation_discrepancy"
                ed_st = "modified_non_material"
                notes = [f"Localized naming discrepancy across locales: {changed_locs}."]
                review_req = True
            elif changed_locs or editorial_note_only:
                cls = "non_material_editorial_change"
                ed_st = "modified_non_material"
                notes = ["Non-material editorial update detected; commercial approval preserved."]
                review_req = False
            elif live_st == "not_observed_live":
                cls = "repo_live_divergence"
                ed_st = "present"
                notes = ["Present in repository but not observed on verified live service pages."]
                source_conflicts.append(f"{sid}: present in repository but not observed live.")
                review_req = True
            else:
                cls = "unchanged"
                ed_st = "present"
                notes = []
                review_req = False

        _bump(cls)
        entries.append(
            ServiceReconciliationEntry(
                service_id=sid,
                classification=cls,
                editorial_status=ed_st,
                live_publication_status=live_st,
                commercial_status=comm_status,
                approval_decision=app_dec,
                review_required=review_req,
                observed_locales=obs_locs,
                notes=notes,
            )
        )

    # Added services (only when GitHub retrieval is complete)
    if github_complete and repo_has_catalog:
        for sid, r_item in sorted(repo_by_id.items()):
            if sid in existing_by_id:
                continue
            _bump("added_service")
            entries.append(
                ServiceReconciliationEntry(
                    service_id=sid,
                    classification="added_service",
                    editorial_status="added",
                    live_publication_status="unverified",
                    commercial_status="needs_human_review",
                    approval_decision="review_required",
                    review_required=True,
                    notes=["Newly discovered service in repository; requires human commercial approval (never auto-ready)."],
                )
            )

    if not github_complete:
        overall: ReconciliationClassification = "incomplete_or_unverified_source"
    elif counts.get("added_service", 0) > 0:
        overall = "added_service"
    elif counts.get("confirmed_removed_service", 0) > 0:
        overall = "confirmed_removed_service"
    elif counts.get("material_service_change", 0) > 0:
        overall = "material_service_change"
    elif counts.get("translation_discrepancy", 0) > 0:
        overall = "translation_discrepancy"
    elif counts.get("repo_live_divergence", 0) > 0:
        overall = "repo_live_divergence"
    elif counts.get("non_material_editorial_change", 0) > 0:
        overall = "non_material_editorial_change"
    else:
        overall = "unchanged"

    material_detected = any(
        counts.get(k, 0) > 0
        for k in ("added_service", "confirmed_removed_service", "material_service_change")
    )
    requires_review = material_detected or bool(ambiguous_renames) or counts.get("translation_discrepancy", 0) > 0 or counts.get("repo_live_divergence", 0) > 0
    safe_to_stage = github_complete and (
        material_detected
        or counts.get("non_material_editorial_change", 0) > 0
        or counts.get("translation_discrepancy", 0) > 0
    )

    diff_rep: Optional[KnowledgeDiffReport] = None
    if safe_to_stage:
        # Compute semantic diff reusing existing diff_knowledge_snapshots
        prelim = KnowledgeReconciliationReport(
            reconciled_at=now_iso,
            active_snapshot_id=active_snapshot.snapshot_id,
            active_approval_revision=active_snapshot.approval_revision,
            github_status=github_result.status,
            resolved_commit_sha=github_result.resolved_commit_sha,
            website_status=website_status,
            overall_classification=overall,
            requires_human_review=requires_review,
            safe_to_stage_snapshot=safe_to_stage,
            material_changes_detected=material_detected,
            service_entries=entries,
            ambiguous_renames=ambiguous_renames,
            source_conflicts=source_conflicts,
            summary_counts=counts,
        )
        proposed_snap = build_proposed_snapshot_from_reconciliation(
            active_snapshot,
            github_result,
            prelim,
        )
        diff_rep = diff_knowledge_snapshots(active_snapshot, proposed_snap)

    return KnowledgeReconciliationReport(
        reconciled_at=now_iso,
        active_snapshot_id=active_snapshot.snapshot_id,
        active_approval_revision=active_snapshot.approval_revision,
        github_status=github_result.status,
        resolved_commit_sha=github_result.resolved_commit_sha,
        website_status=website_status,
        overall_classification=overall,
        requires_human_review=requires_review,
        safe_to_stage_snapshot=safe_to_stage,
        material_changes_detected=material_detected,
        service_entries=entries,
        ambiguous_renames=ambiguous_renames,
        source_conflicts=source_conflicts,
        diff_report=diff_rep,
        summary_counts=counts,
    )
