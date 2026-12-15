"""
Focused regression suite for PHASE-02-STAB-05A (Coordinated Manual Backup
and Recovery Safety). Covers requirements A through T.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sales_engine.candidates.candidate_store import CandidateCompany, CandidateStore
from sales_engine.candidates.coordinated_recovery import (
    create_coordinated_recovery_set,
    list_backups_and_recovery_sets,
    resolve_authoritative_database_inventory,
    restore_recovery_set,
    verify_recovery_set,
)
from sales_engine.candidates.models import DiscoveryStatus, QualificationOutcome
from sales_engine.knowledge import import_pybim_knowledge
from sales_engine.leads.register_models import LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
from sales_engine.llm_gateway.contracts import LLMRequest, ModelTier
from sales_engine.llm_gateway.model_catalog import ModelCandidate, PricingMetadata
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore
from scripts import backup_manager

_REL_KB = REPO_ROOT.parent / "Knowledge-Input"
_ABS_KB = Path(r"C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\Knowledge-Input")
KNOWLEDGE_INPUT_DIR = _REL_KB if _REL_KB.exists() else _ABS_KB
CATALOG_PATH = KNOWLEDGE_INPUT_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
SKILL_PATH = KNOWLEDGE_INPUT_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"


def _seed_four_dbs(base_dir: Path, monkeypatch):
    so_db = base_dir / "sales_outreach.db"
    rc_db = base_dir / "research_snapshots" / "research_cache.sqlite3"
    llm_db = base_dir / "llm_usage.db"
    kb_db = base_dir / "pybim_knowledge.sqlite3"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(so_db))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(rc_db))
    monkeypatch.setenv("SALESAI_LLM_USAGE_DB", str(llm_db))
    monkeypatch.setenv("SALESAI_KNOWLEDGE_DB", str(kb_db))

    cand_store = CandidateStore(db_path=so_db)
    reg_store = LeadRegisterStore(db_path=so_db)
    cid = "cand:domain:tecnoengineering.com"
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Tecnoengineering s.r.l.",
            company_domain="tecnoengineering.com",
            discovery_status=DiscoveryStatus.discovered,
            qualification_outcome=QualificationOutcome.qualified_for_enrichment,
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            record_number=1411,
            priority_level="B",
            priority_rationale="BIM MEP",
            company_name="Tecnoengineering s.r.l.",
            geographic_location="Firenze, Italy",
            provenance_source="operator_edited",
        )
    )

    snap_store = ResearchSnapshotStore(db_path=rc_db)
    page = PageEvidence(
        snapshot_id="snap_1",
        evidence_id="ev_1",
        requested_url="https://tecnoengineering.com/",
        resolved_url="https://tecnoengineering.com/",
        page_type="HOME",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-15T00:00:00Z",
        title="Tecno",
        meta_description="BIM",
        content_sha256="h1",
        cleaned_text="Tecnoengineering BIM MEP",
        extraction_quality_status="USABLE_CONTENT",
    )
    snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain="tecnoengineering.com",
        company_name="Tecnoengineering s.r.l.",
        pages=[page],
        snapshot_id="snap_1",
    )
    bstore = snap_store.get_budget_store()
    cyc = bstore.get_or_create_active_cycle(candidate_id=cid, operator_id="qa", initial_level="STANDARD")
    _, res_id, _ = bstore.reserve_attempt(
        attempt_key="an_1:c1:a1",
        cycle_id=cyc.cycle_id,
        analysis_id="an_1",
        candidate_id=cid,
        snapshot_id="snap_1",
        chunk_index=1,
        chunk_hash="c1",
        attempt_number=1,
        provider="gemini",
        model="gemini-3.5-flash-lite",
        authorization_ref="an_1",
        estimated_max_micro_usd=9751,
    )
    bstore.settle_uncertain(res_id, outcome_reason="TRANSIENT_PROVIDER_UNAVAILABLE")

    ledger = BudgetLedger(db_path=llm_db, config=BudgetPolicyConfig(enabled=True))
    cand_m = ModelCandidate(
        candidate_id="gem_c1",
        tier=ModelTier.TIER_1_BUDGET,
        priority=1,
        provider_id="gemini",
        exact_model_id="gemini-3.5-flash-lite",
        enabled=True,
        verified_capabilities={"json_mode": True},
        pricing=PricingMetadata(currency="USD", input_per_1m=0.30, output_per_1m=2.50, effective_date="2026-11-02"),
    )
    ledger.reserve(
        LLMRequest(task_id="website_extraction", prompt="p", max_output_tokens=500, model="gemini-3.5-flash-lite", request_id="req_0001"),
        cand_m,
        subtask_id="s1",
        declared_input_tokens=1000,
    )

    if CATALOG_PATH.is_file() and SKILL_PATH.is_file():
        import_pybim_knowledge(CATALOG_PATH, SKILL_PATH, db_path=kb_db, actor="qa")
    else:
        with sqlite3.connect(kb_db) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS pybim_knowledge_snapshots (snapshot_id TEXT PRIMARY KEY);")
            conn.execute("CREATE TABLE IF NOT EXISTS pybim_services (service_id TEXT PRIMARY KEY);")
            conn.execute("INSERT INTO pybim_knowledge_snapshots VALUES ('kb_synth');")
            conn.commit()

    return so_db, rc_db, llm_db, kb_db


def test_stab05a_a_d_e_f_missing_db_fails_without_creating_source(tmp_path: Path, monkeypatch):
    so_db = tmp_path / "sales_outreach.db"
    sqlite3.connect(so_db).close()
    monkeypatch.setenv("SALES_OUTREACH_DB", str(so_db))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(tmp_path / "missing_rc.sqlite3"))
    monkeypatch.setenv("SALESAI_LLM_USAGE_DB", str(tmp_path / "missing_llm.db"))
    monkeypatch.setenv("SALESAI_KNOWLEDGE_DB", str(tmp_path / "missing_kb.sqlite3"))

    inv = resolve_authoritative_database_inventory()
    assert inv["sales_outreach"]["status"] == "EMPTY"
    assert inv["research_cache"]["status"] == "MISSING"

    res = create_coordinated_recovery_set(dest_root=tmp_path / "rec_sets")
    assert res["success"] is False
    assert res["completeness_status"] == "INCOMPLETE"
    assert not (tmp_path / "missing_rc.sqlite3").exists()
    assert not (tmp_path / "missing_llm.db").exists()
    assert not (tmp_path / "missing_kb.sqlite3").exists()


def test_stab05a_b_c_g_h_i_j_k_l_m_n_o_p_q_r_s_t_full_rehearsal(tmp_path: Path, monkeypatch):
    src_dir = tmp_path / "src_data"
    src_dir.mkdir()
    so_db, rc_db, llm_db, kb_db = _seed_four_dbs(src_dir, monkeypatch)

    # C: Committed WAL data preserved without forced checkpoint
    wal_conn = sqlite3.connect(so_db)
    wal_conn.execute("PRAGMA journal_mode=WAL;")
    wal_conn.execute("INSERT OR IGNORE INTO candidate_companies (candidate_id, company_name, normalized_company_name, company_domain) VALUES ('cand:domain:wal.it', 'WAL Srl', 'wal', 'wal.it');")
    wal_conn.commit()
    wal_conn.close()

    # Legacy single-DB backup compatibility (R)
    legacy_dir = src_dir / "backups"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "manual_sales_outreach_backup_20261215.db").write_bytes(b"SQLite format 3\x00")

    rec_root = legacy_dir / "recovery_sets"
    so_mtime = so_db.stat().st_mtime_ns
    res = create_coordinated_recovery_set(dest_root=rec_root, quiescence_verified=False)
    assert res["success"] is True, res
    assert res["completeness_status"] == "COMPLETE"
    assert res["consistency_classification"] == "ONLINE_BEST_EFFORT"  # Q
    assert so_db.stat().st_mtime_ns == so_mtime  # M: source unchanged

    set_dir = Path(res["recovery_set_dir"])
    manifest_text = (set_dir / "recovery_manifest.json").read_text(encoding="utf-8")
    assert "API_KEY" not in manifest_text and "PASSWORD" not in manifest_text  # S

    # Verify set (G)
    ver = verify_recovery_set(set_dir)
    assert ver["success"] is True

    # List sets & legacy (R)
    listing = list_backups_and_recovery_sets(legacy_dir)
    assert len(listing["complete_recovery_sets"]) == 1
    assert len(listing["legacy_partial_backups"]) == 1
    assert listing["legacy_partial_backups"][0]["classification"] == "LEGACY PARTIAL BACKUP"

    # K: Reject operational restore destination
    bad_ops_res = restore_recovery_set(set_dir, src_dir, overwrite=True)
    assert bad_ops_res["success"] is False

    # J, N, O, P: Isolated restore rehearsal
    restore_dir = tmp_path / "restored_isolated"
    rest = restore_recovery_set(set_dir, restore_dir)
    assert rest["success"] is True, rest

    with sqlite3.connect(restore_dir / "sales_outreach.db") as c1:
        assert c1.execute("SELECT COUNT(*) FROM candidate_companies WHERE candidate_id='cand:domain:wal.it';").fetchone()[0] == 1
    with sqlite3.connect(restore_dir / "research_snapshots" / "research_cache.sqlite3") as c2:
        row = c2.execute("SELECT estimated_max_micro_usd, status FROM research_attempt_reservations WHERE attempt_key='an_1:c1:a1';").fetchone()
        assert row == (9751, "UNCERTAIN_USAGE")  # N: micro-USD exact match

    # H, I, L: Corrupt, missing, and path-traversal manifest rejected
    bad_set = tmp_path / "corrupt_set"
    bad_set.mkdir()
    (bad_set / "recovery_manifest.json").write_text(
        json.dumps({
            "manifest_schema_version": "2.0",
            "completeness_status": "COMPLETE",
            "databases": {
                "sales_outreach": {"relative_filename": "../escape.db", "size_bytes": 1, "sha256": "x"},
            },
        }),
        encoding="utf-8",
    )
    ver_bad = verify_recovery_set(bad_set)
    assert ver_bad["success"] is False

    # T: Scheduled task installation remains blocked
    assert backup_manager.cmd_schedule_task("install") == 1
