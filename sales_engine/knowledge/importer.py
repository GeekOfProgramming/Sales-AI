from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sales_engine.knowledge.models import (
    ALLOWED_COMMERCIAL_STATUSES,
    BusinessIdentityRecord,
    CommercialSafetyPolicy,
    CrossCuttingPackageRecord,
    LanguagePolicyOverlay,
    PybimKnowledgeSnapshot,
    ServiceCatalogItem,
    ServiceFamilyRecord,
    SourceProvenance,
)
from sales_engine.knowledge.store import PybimKnowledgeStore, resolve_knowledge_db_path

EXPECTED_CATALOG_SCHEMA = "pybim.service-catalog/2.5"


class KnowledgeValidationError(ValueError):
    """Raised when source knowledge files fail schema or provenance validation."""


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _extract_email_master_identity(skill_text: str, skill_filename: str, skill_sha256: str) -> BusinessIdentityRecord:
    """
    Extract strictly supported identity and commercial positioning facts from Email Master.
    Does not fabricate credentials, headcount, or customer demand.
    """
    if "pyBIM" not in skill_text or "MODE-A" not in skill_text or "MODE-B" not in skill_text or "MODE-C" not in skill_text:
        raise KnowledgeValidationError(
            "Email Master markdown is missing required pyBIM identity or MODE-A/MODE-B/MODE-C definitions."
        )
    return BusinessIdentityRecord(
        brand_name="pyBIM",
        base_location="Padua, Italy",
        positioning_summary=(
            "Specialized external technical BIM team based in Padua, Italy, serving AEC firms "
            "through agreed technical deliverables without claiming statutory certification or prime-contractor authority."
        ),
        relationship_modes={
            "MODE-A": {
                "label": "External Delivery Partner",
                "summary": "One-direction external technical delivery on recipient projects under their requirements; no reciprocal referrals.",
                "proven_demand": False,
            },
            "MODE-B": {
                "label": "Reciprocal Collaboration",
                "summary": "Peer-level two-way complementary technical collaboration subject to scope, competence, and availability; no guaranteed referrals.",
                "proven_demand": False,
            },
            "MODE-C": {
                "label": "Combined Approach",
                "summary": "Concrete external technical support first, plus optional two-way collaboration where suitable.",
                "proven_demand": False,
            },
        },
        crm_priority_separation_rule=(
            "CRM Priority (GRADE-A/B/C/UNKNOWN) is commercial lead priority only and must remain separate "
            "from Email Mode (MODE-A/B/C) and technical service selection."
        ),
        email_master_reference={
            "filename": skill_filename,
            "version": "2.5",
            "sha256": skill_sha256,
            "effective_date": "2026-12-01",
            "human_review_required": True,
        },
    )


def validate_knowledge_sources(
    catalog_path: str | Path,
    email_master_path: Optional[str | Path] = None,
) -> Tuple[Dict[str, Any], str, Optional[str], Optional[str]]:
    """
    Validate raw JSON catalogue and optional Email Master markdown before persistence.
    Returns (parsed_catalog, catalog_sha256, skill_text, skill_sha256).
    """
    cat_p = Path(catalog_path)
    if not cat_p.is_file():
        raise KnowledgeValidationError(f"Missing required knowledge catalogue file: '{cat_p}'")

    raw_cat = cat_p.read_bytes()
    cat_sha = _sha256_bytes(raw_cat)
    try:
        data = json.loads(raw_cat.decode("utf-8"))
    except Exception as exc:
        raise KnowledgeValidationError(f"Invalid JSON in knowledge catalogue '{cat_p}': {exc}") from exc

    if not isinstance(data, dict):
        raise KnowledgeValidationError("Knowledge catalogue root must be a JSON object.")

    schema = data.get("schema")
    if schema != EXPECTED_CATALOG_SCHEMA:
        raise KnowledgeValidationError(
            f"Unsupported catalogue schema '{schema}'; expected '{EXPECTED_CATALOG_SCHEMA}'."
        )

    source = data.get("source")
    if not isinstance(source, dict):
        raise KnowledgeValidationError("Catalogue is missing required 'source' provenance object.")
    for req_src_key in ("source_repo", "source_ref", "source_date", "last_rechecked_date", "canonical_service_urls"):
        if not source.get(req_src_key):
            raise KnowledgeValidationError(f"Catalogue source provenance missing required field '{req_src_key}'.")

    families = data.get("families")
    if not isinstance(families, list) or not families:
        raise KnowledgeValidationError("Catalogue must contain a non-empty 'families' list.")

    seen_service_ids = set()
    for fam in families:
        if not isinstance(fam, dict) or "family_number" not in fam or not isinstance(fam.get("items"), list):
            raise KnowledgeValidationError("Each family entry must be an object with 'family_number' and 'items'.")
        for item in fam["items"]:
            if not isinstance(item, dict):
                raise KnowledgeValidationError("Each service item must be a JSON object.")
            sid = (item.get("service_id") or "").strip()
            if not sid:
                raise KnowledgeValidationError("Service item missing non-empty 'service_id'.")
            if sid in seen_service_ids:
                raise KnowledgeValidationError(f"Duplicate service_id detected in catalogue: '{sid}'.")
            seen_service_ids.add(sid)

            c_status = item.get("commercial_status")
            if c_status not in ALLOWED_COMMERCIAL_STATUSES:
                raise KnowledgeValidationError(
                    f"Service '{sid}' has invalid commercial_status '{c_status}'."
                )

            names = item.get("names")
            if not isinstance(names, dict) or not any(names.get(k) for k in ("en", "it", "de", "fa")):
                raise KnowledgeValidationError(f"Service '{sid}' missing localized 'names'.")

    if not seen_service_ids:
        raise KnowledgeValidationError("Catalogue contains zero service items.")

    packages = data.get("cross_cutting_packages") or []
    if not isinstance(packages, list):
        raise KnowledgeValidationError("'cross_cutting_packages' must be a list.")
    for pkg in packages:
        pid = (pkg.get("id") or "").strip() if isinstance(pkg, dict) else ""
        if not pid:
            raise KnowledgeValidationError("Cross-cutting package missing 'id'.")
        if pid in seen_service_ids:
            raise KnowledgeValidationError(f"Cross-cutting package '{pid}' collides with a service_id.")
        if pkg.get("status") not in ALLOWED_COMMERCIAL_STATUSES:
            raise KnowledgeValidationError(f"Cross-cutting package '{pid}' has invalid status '{pkg.get('status')}'.")

    skill_text: Optional[str] = None
    skill_sha: Optional[str] = None
    if email_master_path is not None:
        sk_p = Path(email_master_path)
        if not sk_p.is_file():
            raise KnowledgeValidationError(f"Missing required Email Master file: '{sk_p}'")
        raw_sk = sk_p.read_bytes()
        skill_sha = _sha256_bytes(raw_sk)
        skill_text = raw_sk.decode("utf-8")

    return data, cat_sha, skill_text, skill_sha


def build_knowledge_snapshot(
    catalog_path: str | Path,
    email_master_path: Optional[str | Path] = None,
    *,
    language_policy: Optional[LanguagePolicyOverlay] = None,
) -> PybimKnowledgeSnapshot:
    """Validate and construct an immutable PybimKnowledgeSnapshot without DB writes."""
    data, cat_sha, skill_text, skill_sha = validate_knowledge_sources(
        catalog_path=catalog_path,
        email_master_path=email_master_path,
    )
    cat_p = Path(catalog_path)
    src = data["source"]
    now_iso = datetime.now(timezone.utc).isoformat()

    skill_filename = Path(email_master_path).name if email_master_path else None
    if skill_text is not None and skill_sha is not None and skill_filename is not None:
        identity = _extract_email_master_identity(skill_text, skill_filename, skill_sha)
    else:
        identity = BusinessIdentityRecord()

    families: List[ServiceFamilyRecord] = []
    services: List[ServiceCatalogItem] = []
    for fam in data["families"]:
        f_num = int(fam["family_number"])
        f_sids: List[str] = []
        for item in fam["items"]:
            sid = item["service_id"].strip()
            f_sids.append(sid)
            services.append(
                ServiceCatalogItem(
                    service_id=sid,
                    family_number=f_num,
                    names=dict(item["names"]),
                    description_fa=item.get("description_fa") or "",
                    audiences=list(item.get("audiences") or []),
                    deliverable_example_fa=item.get("deliverable_example_fa") or "",
                    commercial_status=item["commercial_status"],
                    review_required=bool(item.get("review_required", False)),
                )
            )
        families.append(
            ServiceFamilyRecord(
                family_number=f_num,
                names=dict(fam.get("names") or {}),
                summary_fa=fam.get("summary_fa") or "",
                service_ids=f_sids,
            )
        )

    packages: List[CrossCuttingPackageRecord] = [
        CrossCuttingPackageRecord(
            package_id=pkg["id"].strip(),
            names=dict(pkg.get("names") or {}),
            status=pkg["status"],
            description_fa=pkg.get("description_fa") or "",
            audiences=list(pkg.get("audiences") or []),
            deliverables_fa=list(pkg.get("deliverables_fa") or []),
        )
        for pkg in (data.get("cross_cutting_packages") or [])
    ]

    pol_raw = data.get("business_status_policy") or {}
    commercial_policy = CommercialSafetyPolicy(
        approval_basis=pol_raw.get("approval_basis") or "",
        status_labels=dict(pol_raw.get("status_labels") or {}),
        scope_boundaries=list(pol_raw.get("scope_boundaries") or []),
    )

    provenance = SourceProvenance(
        source_filename=cat_p.name,
        source_schema=data["schema"],
        source_version="2.5",
        sha256_checksum=cat_sha,
        imported_at=now_iso,
        source_date=str(src["source_date"]),
        last_rechecked_date=str(src["last_rechecked_date"]),
        source_repo=str(src["source_repo"]),
        source_ref=str(src["source_ref"]),
        source_label=str(src.get("source_label") or ""),
        source_paths=list(src.get("source_paths") or []),
        source_blob_sha=dict(src.get("source_blob_sha") or {}),
        canonical_service_urls=dict(src.get("canonical_service_urls") or {}),
        scan_to_bim_notice=str(src.get("scan_to_bim_notice") or ""),
        email_master_filename=skill_filename,
        email_master_sha256=skill_sha,
        email_master_version="2.5" if skill_filename else None,
    )

    eff_lang_policy = language_policy or LanguagePolicyOverlay()
    snap_checksum_material = f"{cat_sha}:{skill_sha or ''}:{eff_lang_policy.overlay_id}"
    snap_checksum = hashlib.sha256(snap_checksum_material.encode("utf-8")).hexdigest()
    snap_id = f"pybim_kb_{snap_checksum[:12]}"

    return PybimKnowledgeSnapshot(
        snapshot_id=snap_id,
        snapshot_checksum=snap_checksum,
        provenance=provenance,
        company_identity=identity,
        language_policy=eff_lang_policy,
        commercial_policy=commercial_policy,
        families=families,
        services=services,
        cross_cutting_packages=packages,
        technical_capability_inventory=data.get("technical_capability_inventory_not_independent_services") or [],
        standards_and_research_inventory=data.get("standards_and_research_inventory_not_certifications") or [],
        roadmap_not_services=data.get("roadmap_not_services") or [],
        homepage_service_packages=data.get("homepage_service_packages") or [],
        service_pages=data.get("service_pages") or {},
        service_page_facts=data.get("service_page_facts") or {},
        email_matching_rules=data.get("email_matching_rules") or {},
        created_at=now_iso,
    )


def import_pybim_knowledge(
    catalog_path: str | Path,
    email_master_path: Optional[str | Path] = None,
    *,
    db_path: Optional[str | Path] = None,
    store: Optional[PybimKnowledgeStore] = None,
    language_policy: Optional[LanguagePolicyOverlay] = None,
    actor: str = "system",
    activate_initial: bool = True,
    parent_snapshot_id: Optional[str] = None,
    fail_on_same_version_conflict: bool = False,
) -> PybimKnowledgeSnapshot:
    """
    Validate sources, build an immutable knowledge snapshot, and idempotently
    persist it to PybimKnowledgeStore without partial writes on error.
    """
    snapshot = build_knowledge_snapshot(
        catalog_path=catalog_path,
        email_master_path=email_master_path,
        language_policy=language_policy,
    )
    snapshot.created_by = actor
    target_db = resolve_knowledge_db_path(db_path=db_path) if store is None else Path(store.db_path)
    target_store = store or PybimKnowledgeStore(db_path=target_db)

    if fail_on_same_version_conflict:
        for existing in target_store.list_snapshots(snapshot.knowledge_id):
            if (
                existing.provenance.source_version == snapshot.provenance.source_version
                and existing.snapshot_checksum != snapshot.snapshot_checksum
            ):
                raise KnowledgeValidationError(
                    f"Version conflict: source_version '{snapshot.provenance.source_version}' already exists "
                    f"with checksum {existing.snapshot_checksum[:12]} (incoming {snapshot.snapshot_checksum[:12]})."
                )

    active = target_store.get_active_snapshot(snapshot.knowledge_id)
    if parent_snapshot_id:
        snapshot.parent_snapshot_id = parent_snapshot_id
    elif active is not None and active.snapshot_checksum != snapshot.snapshot_checksum:
        snapshot.parent_snapshot_id = active.snapshot_id

    saved = target_store.save_snapshot(snapshot, activate_if_first=False)
    if active is None and activate_initial:
        rev = target_store.record_approval_revision(
            saved.snapshot_id,
            actor=actor,
            reason="Initial approved baseline import",
        )
        return target_store.activate_version(
            saved.snapshot_id,
            approval_revision=rev.approval_revision,
            actor=actor,
            reason="Initial baseline activation",
        )
    return saved


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Safe manual pyBIM Knowledge Base importer")
    parser.add_argument("--source", required=True, help="Path to pyBIM_Master_Service_Catalog_v2.5.json")
    parser.add_argument("--email-master", default=None, help="Path to pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md")
    parser.add_argument("--db-path", default=None, help="Target Knowledge DB path (defaults to pybim_knowledge.sqlite3)")
    parser.add_argument("--dry-run", action="store_true", help="Validate sources and print summary without DB writes")
    parser.add_argument("--activate", action="store_true", help="Explicitly activate initial baseline if none active")
    parser.add_argument("--allow-version-conflict", action="store_true", help="Stage conflicting same-version update as proposed")
    parser.add_argument("--actor", default="operator", help="Operator actor identifier")
    args = parser.parse_args(argv)

    snap = build_knowledge_snapshot(args.source, args.email_master)
    target_db = resolve_knowledge_db_path(db_path=args.db_path)
    if args.dry_run:
        print(
            f"[DRY-RUN OK] schema={snap.provenance.source_schema} version={snap.provenance.source_version} "
            f"services={len(snap.services)} families={len(snap.families)} packages={len(snap.cross_cutting_packages)} "
            f"checksum={snap.snapshot_checksum[:12]} target={target_db}"
        )
        return 0

    saved = import_pybim_knowledge(
        args.source,
        args.email_master,
        db_path=target_db,
        actor=args.actor,
        activate_initial=args.activate,
        fail_on_same_version_conflict=not args.allow_version_conflict,
    )
    print(
        f"[IMPORTED] snapshot_id={saved.snapshot_id} version={saved.version_number} "
        f"state={saved.lifecycle_state} active={saved.is_active} db={target_db}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
