import json
import sqlite3
from collections import Counter
from pathlib import Path
import pytest

from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from sales_engine.knowledge import (
    KnowledgeValidationError,
    PybimKnowledgeStore,
    get_crawler_relevance_context,
    get_discovery_knowledge_context,
    get_email_generation_context,
    get_research_evidence_context,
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


KNOWLEDGE_INPUT_DIR = _resolve_knowledge_input_dir()
CATALOG_PATH = KNOWLEDGE_INPUT_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
EMAIL_MASTER_PATH = KNOWLEDGE_INPUT_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"


def test_01_import_real_knowledge_baseline_counts_provenance_and_unicode_roundtrip(tmp_path):
    db_path = tmp_path / "knowledge.db"
    snap = import_pybim_knowledge(
        CATALOG_PATH,
        EMAIL_MASTER_PATH,
        db_path=db_path,
    )

    assert snap.provenance.source_schema == "pybim.service-catalog/2.5"
    assert snap.provenance.source_repo == "GeekOfProgramming/pyBIM"
    assert snap.provenance.source_ref == "development/pybim-content-v1"
    assert snap.provenance.last_rechecked_date == "2026-12-01"
    assert len(snap.provenance.sha256_checksum) == 64
    assert len(snap.provenance.email_master_sha256 or "") == 64

    assert len(snap.families) == 6
    assert {f.family_number: len(f.service_ids) for f in snap.families} == {
        1: 9,
        2: 13,
        3: 12,
        4: 8,
        5: 12,
        6: 8,
    }
    assert len(snap.services) == 62
    assert len({s.service_id for s in snap.services}) == 62
    assert len(snap.cross_cutting_packages) == 3
    assert {p.package_id for p in snap.cross_cutting_packages} == {"X-AUTOMATION", "X-HANDOVER", "X-LV3"}

    status_counts = Counter(s.commercial_status for s in snap.services)
    assert dict(status_counts) == {
        "user_confirmed_ready": 34,
        "catalogued_phase1": 18,
        "user_confirmed_conditional": 10,
    }

    # Verify EN/IT/DE names & Persian descriptions survive SQLite round-trip
    store = PybimKnowledgeStore(db_path=db_path)
    reloaded = store.get_active_snapshot()
    assert reloaded is not None
    assert reloaded.snapshot_id == snap.snapshot_id

    s1_01 = next(s for s in reloaded.services if s.service_id == "S1-01")
    assert s1_01.names["en"]
    assert s1_01.names["it"]
    assert s1_01.names["de"]
    assert s1_01.description_fa and any("\u0600" <= ch <= "\u06ff" for ch in s1_01.description_fa)

    # Cross-cutting packages, technologies, standards, and roadmap remain separate from services
    svc_ids = {s.service_id for s in reloaded.services}
    assert not (svc_ids & {"X-AUTOMATION", "X-HANDOVER", "X-LV3"})
    assert len(reloaded.technical_capability_inventory) == 6
    assert len(reloaded.standards_and_research_inventory) == 6
    assert len(reloaded.roadmap_not_services) == 2


def test_02_idempotent_repeated_import_and_invalid_schema_zero_partial_writes(tmp_path):
    db_path = tmp_path / "knowledge_idemp.db"
    first = import_pybim_knowledge(CATALOG_PATH, EMAIL_MASTER_PATH, db_path=db_path)
    second = import_pybim_knowledge(CATALOG_PATH, EMAIL_MASTER_PATH, db_path=db_path)
    assert second.snapshot_id == first.snapshot_id

    with sqlite3.connect(str(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pybim_knowledge_snapshots").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM pybim_services").fetchone()[0] == 62

    # Invalid schema / duplicate ID must fail cleanly with zero writes to a fresh DB
    bad_cat = tmp_path / "bad_catalog.json"
    bad_cat.write_text(json.dumps({"schema": "wrong.schema/1.0", "families": []}), encoding="utf-8")
    bad_db = tmp_path / "bad.db"
    with pytest.raises(KnowledgeValidationError):
        import_pybim_knowledge(bad_cat, EMAIL_MASTER_PATH, db_path=bad_db)
    assert not bad_db.exists()


def test_03_commercial_safety_language_overlay_and_consumer_accessors(tmp_path):
    db_path = tmp_path / "knowledge_acc.db"
    snap = import_pybim_knowledge(CATALOG_PATH, EMAIL_MASTER_PATH, db_path=db_path)

    # Discovery accessor preserves approved 30/40/20/0/5/5 weights
    disc_ctx = get_discovery_knowledge_context(snap)
    assert disc_ctx["approved_discovery_weights"] == dict(DiscoveryStrategyProfile().weights)
    assert disc_ctx["approved_discovery_weights"] == {
        "service_industry_relevance": 30,
        "bim_revit_digital_signals": 40,
        "commercial_opportunity": 20,
        "geographic_relevance": 0,
        "project_technical_capacity": 5,
        "business_contact_info": 5,
    }
    assert disc_ctx["relationship_modes"]["MODE-A"]["proven_demand"] is False

    # Crawler accessor keeps non-service boundaries distinct
    crawl_ctx = get_crawler_relevance_context(snap)
    assert crawl_ctx["service_count"] == 62
    assert len(crawl_ctx["non_service_boundaries"]["roadmap_keys"]) == 2

    # Research accessor enforces any-language evidence + selected-language 13-field output
    res_ctx = get_research_evidence_context(snap)
    assert res_ctx["language_policy"]["research_accept_any_language"] is True
    assert res_ctx["language_policy"]["research_preserve_original_language"] is True
    assert res_ctx["language_policy"]["preserve_official_identifiers"] is True
    assert "supplied survey data" in res_ctx["scan_to_bim_notice"].lower()

    # Email accessor enforces Italy -> 'it', all other markets -> 'en' (overrides older DE rule)
    assert get_email_generation_context(snap, market="Italy")["outbound_language"] == "it"
    assert get_email_generation_context(snap, market="Germany")["outbound_language"] == "en"
    assert get_email_generation_context(snap, market="France")["outbound_language"] == "en"
    assert get_email_generation_context(snap, market=None)["outbound_language"] == "en"

    email_ctx = get_email_generation_context(snap, market="Italy")
    assert any("Scan-to-BIM is conditional" in b for b in email_ctx["scope_boundaries"])
    assert any("Revit automation is conditional" in b for b in email_ctx["scope_boundaries"])
    assert any("CAD rebar/steel details are conditional" in b for b in email_ctx["scope_boundaries"])
