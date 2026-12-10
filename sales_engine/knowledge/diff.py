from __future__ import annotations

import json
from typing import Any, Dict, List

from sales_engine.knowledge.models import (
    CrossCuttingPackageRecord,
    DiffChangeType,
    KnowledgeDiffItem,
    KnowledgeDiffReport,
    PybimKnowledgeSnapshot,
    ServiceCatalogItem,
)


def _norm_str(val: Any) -> str:
    return " ".join(str(val or "").split())


def _canonical_json(obj: Any) -> str:
    if isinstance(obj, str):
        return _norm_str(obj)
    if isinstance(obj, list):
        return json.dumps([json.loads(_canonical_json(x)) if isinstance(x, (dict, list)) else _norm_str(x) if isinstance(x, str) else x for x in obj], sort_keys=True, ensure_ascii=False)
    if isinstance(obj, dict):
        normed = {
            str(k): (json.loads(_canonical_json(v)) if isinstance(v, (dict, list)) else _norm_str(v) if isinstance(v, str) else v)
            for k, v in obj.items()
        }
        return json.dumps(normed, sort_keys=True, ensure_ascii=False)
    return json.dumps(obj, sort_keys=True, ensure_ascii=False)


def _service_snapshot_fields(svc: ServiceCatalogItem) -> Dict[str, str]:
    return {
        "family_number": str(svc.family_number),
        "names": _canonical_json(svc.names),
        "description_fa": _norm_str(svc.description_fa),
        "audiences": _canonical_json(sorted(svc.audiences)),
        "deliverable_example_fa": _norm_str(svc.deliverable_example_fa),
        "commercial_status": str(svc.commercial_status),
        "review_required": str(bool(svc.review_required)),
    }


def _package_snapshot_fields(pkg: CrossCuttingPackageRecord) -> Dict[str, str]:
    return {
        "names": _canonical_json(pkg.names),
        "status": str(pkg.status),
        "description_fa": _norm_str(pkg.description_fa),
        "audiences": _canonical_json(sorted(pkg.audiences)),
        "deliverables_fa": _canonical_json(pkg.deliverables_fa),
    }


def diff_knowledge_snapshots(
    base: PybimKnowledgeSnapshot,
    target: PybimKnowledgeSnapshot,
) -> KnowledgeDiffReport:
    """
    Deterministic structured comparison between two knowledge snapshots.
    Ignores JSON key ordering and harmless whitespace normalization.
    Marks changes to scope, deliverables, restrictions, names, or families as material.
    """
    base_svcs = {s.service_id: s for s in base.services}
    target_svcs = {s.service_id: s for s in target.services}
    all_sids = sorted(set(base_svcs) | set(target_svcs))

    service_diffs: List[KnowledgeDiffItem] = []
    counts = {"unchanged": 0, "added": 0, "modified": 0, "removed": 0}

    for sid in all_sids:
        b = base_svcs.get(sid)
        t = target_svcs.get(sid)
        if b is None and t is not None:
            counts["added"] += 1
            service_diffs.append(
                KnowledgeDiffItem(
                    item_id=sid,
                    change_type="added",
                    material_change=True,
                    changed_fields=["service_added"],
                    details={"commercial_status": t.commercial_status},
                )
            )
        elif t is None and b is not None:
            counts["removed"] += 1
            service_diffs.append(
                KnowledgeDiffItem(
                    item_id=sid,
                    change_type="removed",
                    material_change=True,
                    changed_fields=["service_removed"],
                    details={"previous_status": b.commercial_status},
                )
            )
        elif b is not None and t is not None:
            bf = _service_snapshot_fields(b)
            tf = _service_snapshot_fields(t)
            changed = [k for k in bf if bf[k] != tf[k]]
            if not changed:
                counts["unchanged"] += 1
                service_diffs.append(
                    KnowledgeDiffItem(
                        item_id=sid,
                        change_type="unchanged",
                        material_change=False,
                    )
                )
            else:
                counts["modified"] += 1
                service_diffs.append(
                    KnowledgeDiffItem(
                        item_id=sid,
                        change_type="modified",
                        material_change=True,
                        changed_fields=changed,
                    )
                )

    base_pkgs = {p.package_id: p for p in base.cross_cutting_packages}
    target_pkgs = {p.package_id: p for p in target.cross_cutting_packages}
    package_diffs: List[KnowledgeDiffItem] = []
    for pid in sorted(set(base_pkgs) | set(target_pkgs)):
        bp = base_pkgs.get(pid)
        tp = target_pkgs.get(pid)
        if bp is None and tp is not None:
            package_diffs.append(KnowledgeDiffItem(item_id=pid, change_type="added", material_change=True))
        elif tp is None and bp is not None:
            package_diffs.append(KnowledgeDiffItem(item_id=pid, change_type="removed", material_change=True))
        elif bp is not None and tp is not None:
            bpf = _package_snapshot_fields(bp)
            tpf = _package_snapshot_fields(tp)
            changed = [k for k in bpf if bpf[k] != tpf[k]]
            package_diffs.append(
                KnowledgeDiffItem(
                    item_id=pid,
                    change_type="modified" if changed else "unchanged",
                    material_change=bool(changed),
                    changed_fields=changed,
                )
            )

    inventory_diffs: Dict[str, DiffChangeType] = {
        "technical_capability_inventory": (
            "unchanged"
            if _canonical_json(base.technical_capability_inventory) == _canonical_json(target.technical_capability_inventory)
            else "modified"
        ),
        "standards_and_research_inventory": (
            "unchanged"
            if _canonical_json(base.standards_and_research_inventory) == _canonical_json(target.standards_and_research_inventory)
            else "modified"
        ),
        "roadmap_not_services": (
            "unchanged"
            if _canonical_json(base.roadmap_not_services) == _canonical_json(target.roadmap_not_services)
            else "modified"
        ),
    }

    return KnowledgeDiffReport(
        base_snapshot_id=base.snapshot_id,
        target_snapshot_id=target.snapshot_id,
        service_diffs=service_diffs,
        package_diffs=package_diffs,
        inventory_diffs=inventory_diffs,
        summary_counts=counts,
    )
