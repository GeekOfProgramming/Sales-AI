import json
import sqlite3
from pathlib import Path
import pytest

from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from sales_engine.knowledge import (
    PybimKnowledgeStore,
    diff_knowledge_snapshots,
    get_discovery_knowledge_context,
    get_email_generation_context,
    import_pybim_knowledge,
)

def _resolve_knowledge_input_dir() -> Path:
    repo_root = Path(__file__).resolve().parent.parent
    for candidate in (
        repo_root.parent / "Knowledge-Input",
        Path(r"C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\Knowledge-Input"),
    ):
        if candidate.is_dir():
            return candidate
    return repo_root.parent / "Knowledge-Input"


LOCAL_INPUT_DIR = _resolve_knowledge_input_dir()
LOCAL_CATALOG_PATH = LOCAL_INPUT_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
LOCAL_SKILL_PATH = LOCAL_INPUT_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"


def _write_synthetic_sources(base_dir: Path, *, suffix: str = "v1", services_override=None, reorder_keys: bool = False):
    services_f1 = services_override or [
        {
            "service_id": "S1-01",
            "names": {"en": "BIM Strategy", "it": "Strategia BIM", "de": "BIM-Strategie", "fa": "استراتژی BIM"},
            "description_fa": "مشاوره استراتژیک BIM و پیاده‌سازی استانداردها",
            "audiences": ["Architecture", "MEP Engineering"],
            "deliverable_example_fa": "گزارش ارزیابی و نقشه راه",
            "commercial_status": "user_confirmed_ready",
            "review_required": False,
        },
        {
            "service_id": "S1-02",
            "names": {"en": "Catalogued Consulting", "it": "Consulenza Fase 1", "de": "Phase-1-Beratung"},
            "description_fa": "خدمت تعریف‌شده در فاز یک",
            "audiences": ["General Contractors"],
            "deliverable_example_fa": "سند اولیه",
            "commercial_status": "catalogued_phase1",
            "review_required": False,
        },
        {
            "service_id": "S6-01",
            "names": {"en": "Scan-to-BIM", "it": "Scan-to-BIM", "de": "Scan-to-BIM"},
            "description_fa": "مدل‌سازی از ابر نقاط تحویلی کارفرما",
            "audiences": ["Architecture"],
            "deliverable_example_fa": "مدل رویت از ابر نقاط",
            "commercial_status": "user_confirmed_conditional",
            "review_required": False,
        },
    ]

    if reorder_keys:
        # Harmless key reordering & whitespace normalization
        services_f1 = [
            {
                "review_required": s["review_required"],
                "commercial_status": s["commercial_status"],
                "deliverable_example_fa": "  " + s["deliverable_example_fa"] + "  ",
                "audiences": list(s["audiences"]),
                "description_fa": s["description_fa"].replace(" ", "   "),
                "names": dict(reversed(list(s["names"].items()))),
                "service_id": s["service_id"],
            }
            for s in services_f1
        ]

    cat_payload = {
        "schema": "pybim.service-catalog/2.5",
        "source": {
            "source_repo": "GeekOfProgramming/pyBIM",
            "source_ref": "development/pybim-content-v1",
            "source_date": "2026-11-30",
            "last_rechecked_date": "2026-12-01",
            "canonical_service_urls": {
                "en": "https://www.pybim.com/en/services",
                "it": "https://www.pybim.it/it/services",
                "de": "https://www.pybim.com/de/services",
            },
            "scan_to_bim_notice": "Scan-to-BIM uses supplied survey data.",
        },
        "families": [
            {
                "family_number": 1,
                "names": {"en": "Consulting", "it": "Consulenza", "de": "Beratung"},
                "summary_fa": "خانواده اول خدمات",
                "items": services_f1,
            }
        ],
        "cross_cutting_packages": [
            {
                "id": "X-AUTOMATION",
                "names": {"en": "Revit Automation", "it": "Automazione Revit", "de": "Revit-Automatisierung"},
                "status": "user_confirmed_conditional",
                "description_fa": "اتوماسیون مشروط رویت",
                "audiences": ["MEP Engineering"],
                "deliverables_fa": ["اسکریپت داینامو"],
            }
        ],
        "technical_capability_inventory_not_independent_services": [{"id": "revit_api", "name": "Revit API"}],
        "standards_and_research_inventory_not_certifications": [{"id": "iso_19650", "name": "ISO 19650"}],
        "roadmap_not_services": [{"id": "cloud_connect", "name": "pyBIM Cloud Connect"}],
        "business_status_policy": {
            "approval_basis": "Owner confirmation",
            "status_labels": {"user_confirmed_ready": "Ready"},
            "scope_boundaries": [
                "Scan-to-BIM is conditional; use client-supplied point cloud inputs.",
                "Project-specific Revit automation is conditional and must be scoped.",
            ],
        },
    }

    cat_file = base_dir / f"catalog_{suffix}.json"
    cat_file.write_text(json.dumps(cat_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    skill_file = base_dir / f"skill_{suffix}.md"
    skill_file.write_text(
        "# pyBIM B2B Email Master v2.5\npyBIM Padua\nMODE-A External Delivery\nMODE-B Reciprocal\nMODE-C Combined\n",
        encoding="utf-8",
    )
    return cat_file, skill_file


def test_01_immutable_versions_idempotency_and_non_material_diff(tmp_path):
    db_path = tmp_path / "kb_ver.db"
    cat1, sk1 = _write_synthetic_sources(tmp_path, suffix="v1")
    snap1 = import_pybim_knowledge(cat1, sk1, db_path=db_path, actor="owner")
    assert snap1.version_number == 1
    assert snap1.lifecycle_state == "active"
    assert snap1.approval_revision == 1

    # Repeated identical import does NOT create duplicate version
    snap1_dup = import_pybim_knowledge(cat1, sk1, db_path=db_path, actor="owner")
    assert snap1_dup.snapshot_id == snap1.snapshot_id
    assert snap1_dup.version_number == 1

    store = PybimKnowledgeStore(db_path=db_path)
    assert len(store.list_snapshots()) == 1

    # Non-material source change (key reordering + whitespace normalization)
    cat_ws, sk_ws = _write_synthetic_sources(tmp_path, suffix="ws", reorder_keys=True)
    snap_ws = import_pybim_knowledge(cat_ws, sk_ws, db_path=db_path, actor="sync_bot")
    assert snap_ws.version_number == 2
    assert snap_ws.lifecycle_state == "proposed"
    # Active version remains snap1 (proposed update never auto-activates!)
    assert store.get_active_snapshot().snapshot_id == snap1.snapshot_id

    diff_ws = diff_knowledge_snapshots(snap1, snap_ws)
    assert diff_ws.summary_counts == {"unchanged": 3, "added": 0, "modified": 0, "removed": 0}


def test_02_diff_added_modified_removed_approval_overlay_and_atomic_activation(tmp_path):
    db_path = tmp_path / "kb_diff.db"
    store = PybimKnowledgeStore(db_path=db_path)

    cat1, sk1 = _write_synthetic_sources(tmp_path, suffix="v1")
    snap1 = import_pybim_knowledge(cat1, sk1, store=store, actor="owner")

    # Approval revision on same source bytes (no source change)
    rev2 = store.record_approval_revision(
        snap1.snapshot_id,
        actor="owner",
        reason="Explicitly confirm S1-02 ready",
        overrides={"S1-02": ("user_confirmed_ready", "Owner confirmed readiness")},
        base_revision=1,
    )
    assert rev2.approval_revision == 2
    assert rev2.service_approvals["S1-02"].approved_status == "user_confirmed_ready"
    # Source status in pybim_services remains untouched ('catalogued_phase1')
    with sqlite3.connect(str(db_path)) as conn:
        src_st = conn.execute(
            "SELECT commercial_status FROM pybim_services WHERE snapshot_id = ? AND service_id = 'S1-02'",
            (snap1.snapshot_id,),
        ).fetchone()[0]
    assert src_st == "catalogued_phase1"

    snap1_rev2 = store.activate_version(snap1.snapshot_id, approval_revision=2, actor="owner", reason="Activate rev2")
    assert snap1_rev2.approval_revision == 2

    # Proposed v2: S1-01 unchanged, S1-02 materially modified, S6-01 removed, S1-99 added
    v2_services = [
        {
            "service_id": "S1-01",
            "names": {"en": "BIM Strategy", "it": "Strategia BIM", "de": "BIM-Strategie", "fa": "استراتژی BIM"},
            "description_fa": "مشاوره استراتژیک BIM و پیاده‌سازی استانداردها",
            "audiences": ["Architecture", "MEP Engineering"],
            "deliverable_example_fa": "گزارش ارزیابی و نقشه راه",
            "commercial_status": "user_confirmed_ready",
            "review_required": False,
        },
        {
            "service_id": "S1-02",
            "names": {"en": "Catalogued Consulting", "it": "Consulenza Fase 1", "de": "Phase-1-Beratung"},
            "description_fa": "دامنه خدمات تغییر یافته با تحویل‌های جدید",
            "audiences": ["General Contractors"],
            "deliverable_example_fa": "گزارش فنی کامل",
            "commercial_status": "user_confirmed_ready",  # Source claims ready; must NOT auto-promote!
            "review_required": False,
        },
        {
            "service_id": "S1-99",
            "names": {"en": "New BIM Service", "it": "Nuovo Servizio", "de": "Neuer Dienst"},
            "description_fa": "خدمت جدید",
            "audiences": ["Architecture"],
            "deliverable_example_fa": "خروجی جدید",
            "commercial_status": "user_confirmed_ready",
            "review_required": False,
        },
    ]
    cat2, sk2 = _write_synthetic_sources(tmp_path, suffix="v2", services_override=v2_services)
    snap2 = import_pybim_knowledge(cat2, sk2, store=store, actor="sync_bot")
    assert snap2.lifecycle_state == "proposed"
    assert snap2.parent_snapshot_id == snap1.snapshot_id

    diff = diff_knowledge_snapshots(snap1, snap2)
    assert diff.summary_counts == {"unchanged": 1, "added": 1, "modified": 1, "removed": 1}

    # Activating unapproved snap2 fails and preserves active snap1_rev2
    with pytest.raises(ValueError, match="unapproved"):
        store.activate_version(snap2.snapshot_id, actor="owner")
    assert store.get_active_snapshot().snapshot_id == snap1.snapshot_id

    # Record approval revision on snap2 based on rev2:
    # - S1-01 unchanged -> retains 'user_confirmed_ready'
    # - S1-02 materially modified -> 'needs_human_review'
    # - S1-99 newly added -> 'needs_human_review'
    # - S6-01 removed -> 'withdrawn'
    rev3 = store.record_approval_revision(
        snap2.snapshot_id,
        actor="owner",
        reason="Review v2 changes",
        base_revision=2,
    )
    assert rev3.service_approvals["S1-01"].approved_status == "user_confirmed_ready"
    assert rev3.service_approvals["S1-02"].approval_decision == "review_required"
    assert rev3.service_approvals["S1-99"].approval_decision == "review_required"
    assert rev3.service_approvals["S6-01"].approval_decision == "withdrawn"

    snap2_active = store.activate_version(snap2.snapshot_id, approval_revision=3, actor="owner", reason="Activate v2")
    assert snap2_active.lifecycle_state == "active"

    # Email context uses approval overlay: only S1-01 is eligible (S1-02 & S1-99 need review; S6-01 removed)
    email_ctx = get_email_generation_context(snap2_active, market="Germany", approval_revision_record=rev3)
    assert [s["service_id"] for s in email_ctx["eligible_services"]] == ["S1-01"]
    assert email_ctx["outbound_language"] == "en"
    assert email_ctx["frozen_ref"]["approval_revision"] == 3

    # Controlled historical reactivation of v1 rev2
    reactivated = store.activate_version(snap1.snapshot_id, approval_revision=2, actor="owner", reason="Rollback to v1 rev2")
    assert reactivated.snapshot_id == snap1.snapshot_id
    assert len(store.get_activation_history()) == 4


def test_03_consumer_version_contract_uses_selected_strategy_profile(tmp_path):
    db_path = tmp_path / "kb_strat.db"
    cat1, sk1 = _write_synthetic_sources(tmp_path, suffix="v1")
    snap = import_pybim_knowledge(cat1, sk1, db_path=db_path, actor="owner")

    custom_strategy = DiscoveryStrategyProfile(
        strategy_id="custom_strat",
        version=3,
        weights={
            "service_industry_relevance": 25,
            "bim_revit_digital_signals": 45,
            "commercial_opportunity": 20,
            "geographic_relevance": 0,
            "project_technical_capacity": 5,
            "business_contact_info": 5,
        },
    )
    ctx = get_discovery_knowledge_context(snap, strategy_profile=custom_strategy)
    assert ctx["strategy_id"] == "custom_strat"
    assert ctx["strategy_version"] == 3
    assert ctx["approved_discovery_weights"]["bim_revit_digital_signals"] == 45
    assert ctx["frozen_ref"]["discovery_strategy_id"] == "custom_strat"
    assert ctx["frozen_ref"]["discovery_strategy_version"] == 3


@pytest.mark.skipif(
    not (LOCAL_CATALOG_PATH.is_file() and LOCAL_SKILL_PATH.is_file()),
    reason="Owner-specific Knowledge-Input directory not present in environment",
)
def test_04_local_original_62_service_source_checksums_and_import(tmp_path):
    db_path = tmp_path / "kb_local_real.db"
    snap = import_pybim_knowledge(LOCAL_CATALOG_PATH, LOCAL_SKILL_PATH, db_path=db_path, actor="owner")
    assert snap.provenance.sha256_checksum == "265705aac151954c1b8c7a33749377f9e816cbd6934c2d5bde92214cfa39a441"
    assert snap.provenance.email_master_sha256 == "e928e412ad9b63bcc00d54014e4880bac37bc0fe2407f65989815a7c65430ee9"
    assert len(snap.services) == 62
    assert len(snap.provenance.sha256_checksum) == 64
    assert len(snap.provenance.email_master_sha256) == 64
