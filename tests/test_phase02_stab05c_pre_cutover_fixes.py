"""
tests/test_phase02_stab05c_pre_cutover_fixes.py
STAB-05C-FIX: Targeted regression tests covering PRE-01 through PRE-06.
Strictly offline, disposable databases only, zero live provider/network calls.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_page(snap_id: str, idx: int, url: str, text: str, page_type: str = "SERVICES"):
    from sales_engine.research.research_store import PageEvidence

    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return PageEvidence(
        snapshot_id=snap_id,
        evidence_id=f"EV_{idx:02d}",
        requested_url=url,
        resolved_url=url,
        page_type=page_type,
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at=datetime.now(timezone.utc).isoformat(),
        title=f"Page {idx}",
        meta_description=None,
        content_sha256=sha,
        cleaned_text=text,
        raw_html=None,
        links=[],
        forms=[],
        structured_data=[],
        extraction_quality_status="CONTENT_VALID",
        body_content_sha256=sha,
        raw_response_sha256=sha,
    )


def test_pre01_authoritative_completed_evidence_resolver_all_cases(tmp_path: Path):
    """
    PRE-01: Verify resolve_verified_analyzed_evidence across:
    - zero completed chunks + stale pre-dispatch legacy analyzed_evidence_ids
    - partial completion (1 completed chunk, 1 failed chunk)
    - retry/resume & duplicate evidence deduplication
    - cross-snapshot isolation
    - legacy completed chunk missing evidence_ids_json provenance (never fabricated)
    - valid historical SUCCESS record preserved
    """
    from sales_engine.research.research_store import (
        AnalysisChunkRecord,
        CompanyAnalysisRecord,
        ResearchSnapshotStore,
    )

    rc_db = tmp_path / "rc.sqlite3"
    store = ResearchSnapshotStore(db_path=rc_db)
    cid = "cand:domain:dta-studio.it"
    now = datetime.now(timezone.utc).isoformat()

    snap1 = store.create_snapshot(
        cid,
        "dta-studio.it",
        "dta studio",
        [
            _make_page("s1", 1, "https://dta-studio.it/", "Architecture and BIM services Torino " * 8),
            _make_page("s1", 2, "https://dta-studio.it/contatti", "Contatti Via Roma 1 Torino " * 8, "CONTACT"),
            _make_page("s1", 3, "https://dta-studio.it/progetti", "Progetti residenziali e BIM " * 8, "PROJECTS"),
        ],
        research_status="complete",
        snapshot_id="snap_pre01_a",
    )
    snap2 = store.create_snapshot(
        cid,
        "dta-studio.it",
        "dta studio",
        [
            _make_page("s2", 1, "https://dta-studio.it/", "Architecture and BIM services Torino " * 8),
        ],
        research_status="complete",
        snapshot_id="snap_pre01_b",
    )

    # 1. Stale legacy plan with pre-dispatch ["EV_01", "EV_02"] and 0 completed chunks (exact DTA bug!)
    store.save_research_plan(
        plan_id="rplan_stale_dta",
        plan_version="2026-12-12.02d01.v1",
        candidate_id=cid,
        cycle_id="cyc_1",
        snapshot_id=snap1.snapshot_id,
        snapshot_checksum=snap1.content_checksum,
        stage="INITIAL",
        research_mode="MISSING_FIELDS",
        target_fields=["business_activities"],
        initial_evidence_ids=["EV_01", "EV_02"],
        supplementary_evidence_ids=[],
        analyzed_evidence_ids=["EV_01", "EV_02"],
        selection_plan_fingerprint="fp_stale",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        transport="auto",
        pricing_version="v1",
        status="IN_PROGRESS",
    )
    # Add failed analysis & failed chunk
    store.save_analysis_record(
        CompanyAnalysisRecord(
            analysis_id="an_failed_1",
            candidate_id=cid,
            snapshot_id=snap1.snapshot_id,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            created_at=now,
            status="FAILED",
            analyzed_pages_count=0,
            proposed_fields={},
        )
    )
    store.save_chunk_checkpoint(
        AnalysisChunkRecord(
            chunk_record_id="chk_fail_1",
            analysis_id="an_failed_1",
            candidate_id=cid,
            snapshot_id=snap1.snapshot_id,
            snapshot_checksum=snap1.content_checksum,
            chunk_index=1,
            total_chunks=1,
            chunk_hash="h_fail",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            schema_version="1.0",
            prompt_version="1.0",
            status="FAILED",
            created_at=now,
            proposed_fields={},
            evidence_ids_json=json.dumps(["EV_01", "EV_02"]),
        )
    )

    res_empty = store.resolve_verified_analyzed_evidence(cid, snap1.snapshot_id, snapshot_pages=snap1.pages)
    assert res_empty["verified_count"] == 0
    assert res_empty["verified_evidence_ids"] == []
    assert res_empty["verification_status"] == "VERIFIED_EMPTY"
    assert res_empty["has_stale_legacy_plan_ids"] is True
    assert res_empty["stale_legacy_ids_ignored"] == ["EV_01", "EV_02"]

    # 2. Partial completion: 1 COMPLETED chunk with ["EV_01", "EV_02"] + duplicate retry checkpoint
    store.save_chunk_checkpoint(
        AnalysisChunkRecord(
            chunk_record_id="chk_ok_1",
            analysis_id="an_partial_1",
            candidate_id=cid,
            snapshot_id=snap1.snapshot_id,
            snapshot_checksum=snap1.content_checksum,
            chunk_index=1,
            total_chunks=2,
            chunk_hash="h_ok1",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            schema_version="1.0",
            prompt_version="1.0",
            status="COMPLETED",
            created_at=now,
            completed_at=now,
            proposed_fields={},
            evidence_ids_json=json.dumps(["EV_01", "EV_02"]),
        )
    )
    store.save_chunk_checkpoint(
        AnalysisChunkRecord(
            chunk_record_id="chk_ok_1_retry",
            analysis_id="an_partial_2",
            candidate_id=cid,
            snapshot_id=snap1.snapshot_id,
            snapshot_checksum=snap1.content_checksum,
            chunk_index=2,
            total_chunks=2,
            chunk_hash="h_ok2",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            schema_version="1.0",
            prompt_version="1.0",
            status="COMPLETED",
            created_at=now,
            completed_at=now,
            proposed_fields={},
            evidence_ids_json=json.dumps(["EV_02", "EV_03"]),
        )
    )
    res_partial = store.resolve_verified_analyzed_evidence(cid, snap1.snapshot_id, snapshot_pages=snap1.pages)
    assert res_partial["verified_evidence_ids"] == ["EV_01", "EV_02", "EV_03"]
    assert res_partial["verified_count"] == 3
    assert res_partial["verification_status"] == "VERIFIED_FROM_CHUNKS"

    # 3. Cross-snapshot isolation: snap2 has 0 completed chunks
    res_snap2 = store.resolve_verified_analyzed_evidence(cid, snap2.snapshot_id, snapshot_pages=snap2.pages)
    assert res_snap2["verified_count"] == 0
    assert res_snap2["verification_status"] == "VERIFIED_EMPTY"

    # 4. Incomplete legacy provenance (completed chunk with NULL evidence_ids_json, no success analysis) -> UNVERIFIED
    store.save_chunk_checkpoint(
        AnalysisChunkRecord(
            chunk_record_id="chk_legacy_noprov",
            analysis_id="an_legacy_noprov",
            candidate_id=cid,
            snapshot_id=snap2.snapshot_id,
            snapshot_checksum=snap2.content_checksum,
            chunk_index=1,
            total_chunks=1,
            chunk_hash="h_leg",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            schema_version="1.0",
            prompt_version="1.0",
            status="COMPLETED",
            created_at=now,
            completed_at=now,
            proposed_fields={},
            evidence_ids_json=None,
        )
    )
    res_unv = store.resolve_verified_analyzed_evidence(cid, snap2.snapshot_id, snapshot_pages=snap2.pages)
    assert res_unv["verified_count"] == 0
    assert res_unv["verification_status"] == "UNVERIFIED_LEGACY_PROVENANCE"
    assert res_unv["completed_chunks_missing_provenance"] == 1

    # 5. Valid historical SUCCESS record + legacy plan -> LEGACY_INFERRED_FROM_SUCCESS
    store.save_analysis_record(
        CompanyAnalysisRecord(
            analysis_id="an_leg_ok",
            candidate_id=cid,
            snapshot_id=snap2.snapshot_id,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            created_at=now,
            status="SUCCESS",
            analyzed_pages_count=1,
            proposed_fields={},
        )
    )
    store.save_research_plan(
        plan_id="rplan_leg_ok",
        plan_version="2026-12-12.02d01.v1",
        candidate_id=cid,
        cycle_id="cyc_1",
        snapshot_id=snap2.snapshot_id,
        snapshot_checksum=snap2.content_checksum,
        stage="INITIAL",
        research_mode="MISSING_FIELDS",
        target_fields=["business_activities"],
        initial_evidence_ids=["EV_01"],
        supplementary_evidence_ids=[],
        analyzed_evidence_ids=["EV_01"],
        selection_plan_fingerprint="fp_leg_ok",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        transport="auto",
        pricing_version="v1",
        status="COMPLETED",
    )
    res_leg_ok = store.resolve_verified_analyzed_evidence(cid, snap2.snapshot_id, snapshot_pages=snap2.pages)
    assert res_leg_ok["verified_evidence_ids"] == ["EV_01"]
    assert res_leg_ok["verified_count"] == 1
    assert res_leg_ok["verification_status"] == "LEGACY_INFERRED_FROM_SUCCESS"


def test_pre02_and_pre03_mail_operations_manual_policy_and_batch_crm_links(tmp_path: Path):
    """
    PRE-02 & PRE-03:
    - /sales/mail-operations displays manual-only policy and zero obsolete 12:15/18:00 text.
    - MailboxRepository.get_crm_links_for_messages returns identical results to per-message lookups in 1 query.
    """
    from sales_engine.inbox.mailbox_repository import MailboxRepository
    from sales_engine.inbox.models import MailboxAccountRecord, MailboxFolderRecord, MailboxMessageRecord, MessageCrmLinkRecord
    from tests.support.authenticated_client import open_authenticated_test_client

    db_file = tmp_path / "mail_ops_pre02_03.db"
    now = datetime.now(timezone.utc).isoformat()
    repo = MailboxRepository(db_path=str(db_file), auto_migrate=True)
    repo.save_account(
        MailboxAccountRecord(
            account_id="acc_info_com",
            email_address="info@pybim.com",
            display_name="pyBIM Info Com",
            provider_type="register_it_imap",
            imap_host="imaps.register.it",
            imap_port=993,
            credential_ref="synthetic_ref_only",
            is_enabled=True,
            created_at=now,
            updated_at=now,
        )
    )
    repo.save_folder(
        MailboxFolderRecord(
            folder_id="fld_inbox_com",
            account_id="acc_info_com",
            folder_name="INBOX",
            folder_role="inbox",
            created_at=now,
            updated_at=now,
        )
    )
    mids = []
    for i in range(1, 6):
        mid = f"msg_pre03_{i}"
        mids.append(mid)
        repo.save_message(
            MailboxMessageRecord(
                message_id=mid,
                account_id="acc_info_com",
                folder_id="fld_inbox_com",
                folder_role="inbox",
                direction="inbound",
                imap_uid=100 + i,
                imap_uidvalidity=1,
                rfc_message_id=f"<m{i}@example.it>",
                from_address=f"sender{i}@example.it",
                from_name=f"Sender {i}",
                to_addresses=["info@pybim.com"],
                subject=f"BIM Inquiry {i}",
                date_utc=now,
                body_plain_text=f"Body {i}",
                parse_status="parsed",
                synced_at=now,
            )
        )
        repo.save_crm_link(
            MessageCrmLinkRecord(
                link_id=f"lnk_{i}",
                message_id=mid,
                candidate_id=f"cand:domain:firm{i}.it",
                link_status="suggested_pending_review",
                link_method="verified_domain",
                link_confidence=0.85,
                evidence_summary="Domain match",
                created_at=now,
                updated_at=now,
            )
        )

    batch = repo.get_crm_links_for_messages(mids)
    assert len(batch) == 5
    for mid in mids:
        single = repo.get_crm_link_for_message(mid)
        assert single is not None
        assert batch[mid].link_id == single.link_id
        assert batch[mid].candidate_id == single.candidate_id

    with open_authenticated_test_client(db_file, role="admin") as sess:
        resp = sess.client.get("/sales/mail-operations")
        assert resp.status_code == 200
        html = resp.text
        assert "MANUAL ONLY" in html
        assert "Automatic Synchronization: <strong>DISABLED</strong>" in html
        assert "Windows Scheduled Task: <strong>RETIRED</strong>" in html
        assert "Next Automatic Run: <strong>NONE</strong>" in html
        assert "12:15" not in html
        assert "18:00" not in html
        assert "Daily Windows Scheduled Task" not in html
        assert "Next Scheduled Run:" not in html
        assert "BIM Inquiry 1" in html


def test_pre04_eager_additive_migration_fresh_legacy_repeated_and_readonly(tmp_path: Path):
    """
    PRE-04: ResearchSnapshotStore.__init__() eagerly migrates all 5 additive columns
    on both fresh and legacy DBs without calling any private helper, is idempotent,
    preserves existing selections, and respects init_db=False read-only paths.
    """
    from sales_engine.research.research_store import ResearchSnapshotStore

    expected_cols = {
        "selection_revision",
        "selected_page_identities_json",
        "needs_review",
        "review_reasons_json",
        "remapped_from_snapshot_id",
    }

    # A. Fresh DB
    fresh_db = tmp_path / "fresh_rc.sqlite3"
    ResearchSnapshotStore(db_path=fresh_db)
    con = sqlite3.connect(str(fresh_db))
    cols_fresh = {r[1] for r in con.execute("PRAGMA table_info(research_page_selections);").fetchall()}
    assert expected_cols.issubset(cols_fresh)
    assert con.execute("PRAGMA integrity_check;").fetchall() == [("ok",)]
    assert con.execute("PRAGMA foreign_key_check;").fetchall() == []
    con.close()

    # B. Legacy DB missing the 5 columns + existing saved selection row
    legacy_db = tmp_path / "legacy_rc.sqlite3"
    con = sqlite3.connect(str(legacy_db))
    con.executescript(
        """
        CREATE TABLE research_snapshots (
            snapshot_id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL, canonical_domain TEXT NOT NULL,
            company_name TEXT NOT NULL, created_at TEXT NOT NULL, completed_at TEXT,
            crawler_version TEXT NOT NULL, parser_version TEXT NOT NULL, dataset_schema_version TEXT NOT NULL,
            research_status TEXT NOT NULL, pages_attempted INTEGER NOT NULL DEFAULT 0,
            pages_succeeded INTEGER NOT NULL DEFAULT 0, content_checksum TEXT NOT NULL, diagnostic_info TEXT
        );
        INSERT INTO research_snapshots VALUES (
            'snap_leg_1', 'cand:domain:leg.it', 'leg.it', 'Legacy Srl', '2026-12-10T00:00:00Z',
            '2026-12-10T00:00:00Z', '2.0', '2.0', '1.0', 'complete', 1, 1, 'chk_leg_1', NULL
        );
        CREATE TABLE research_page_selections (
            selection_id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL, snapshot_id TEXT NOT NULL,
            snapshot_checksum TEXT NOT NULL, selection_mode TEXT NOT NULL, selected_evidence_ids_json TEXT NOT NULL,
            excluded_evidence_ids_json TEXT NOT NULL, content_fingerprints_json TEXT NOT NULL,
            selection_policy_version TEXT NOT NULL, selection_plan_fingerprint TEXT NOT NULL,
            knowledge_provenance_json TEXT, operator_id TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        INSERT INTO research_page_selections VALUES (
            'psel_leg_1', 'cand:domain:leg.it', 'snap_leg_1', 'chk_leg_1', 'MANUAL_OVERRIDE',
            '["EV_01"]', '[]', '{"EV_01":"sha1"}', '2.3.0', 'fp_leg', NULL, 'owner', 1, '2026-12-10T00:00:00Z'
        );
        """
    )
    con.commit()
    con.close()

    # H. Read-only init_db=False must NOT mutate legacy schema
    ro_store = ResearchSnapshotStore(db_path=legacy_db, init_db=False)
    ro_sel = ro_store.get_active_page_selection("cand:domain:leg.it", "snap_leg_1")
    assert ro_sel is not None and ro_sel["selected_evidence_ids"] == ["EV_01"]
    con = sqlite3.connect(str(legacy_db))
    cols_ro = {r[1] for r in con.execute("PRAGMA table_info(research_page_selections);").fetchall()}
    assert "selection_revision" not in cols_ro
    con.close()

    # B/C/D/E. Normal startup initialization twice (idempotent + preserves existing row)
    ResearchSnapshotStore(db_path=legacy_db)
    store2 = ResearchSnapshotStore(db_path=legacy_db)
    con = sqlite3.connect(str(legacy_db))
    cols_after = {r[1] for r in con.execute("PRAGMA table_info(research_page_selections);").fetchall()}
    assert expected_cols.issubset(cols_after)
    assert con.execute("PRAGMA integrity_check;").fetchall() == [("ok",)]
    assert con.execute("PRAGMA foreign_key_check;").fetchall() == []
    con.close()

    sel_after = store2.get_active_page_selection("cand:domain:leg.it", "snap_leg_1")
    assert sel_after is not None
    assert sel_after["selection_id"] == "psel_leg_1"
    assert sel_after["selected_evidence_ids"] == ["EV_01"]
    assert sel_after["selection_revision"] == 1


def test_pre05_backup_manager_cli_four_db_full_backup_list_verify_restore(tmp_path: Path):
    """PRE-05: Verify backup_manager.py CLI full-backup, list-sets, verify-set, restore-set on disposable 4 DBs."""
    from sales_engine.candidates.candidate_store import CandidateStore
    from sales_engine.knowledge import PybimKnowledgeStore
    from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
    from sales_engine.research.research_store import ResearchSnapshotStore

    dbs = tmp_path / "dbs"
    (dbs / "research_snapshots").mkdir(parents=True)
    so_db = dbs / "sales_outreach.db"
    rc_db = dbs / "research_snapshots" / "research_cache.sqlite3"
    llm_db = dbs / "llm_usage.db"
    kb_db = dbs / "pybim_knowledge.sqlite3"
    CandidateStore(db_path=str(so_db))
    ResearchSnapshotStore(db_path=str(rc_db))
    BudgetLedger(db_path=str(llm_db), config=BudgetPolicyConfig(enabled=True))
    PybimKnowledgeStore(db_path=str(kb_db))

    rec_dir = tmp_path / "recovery"
    rest_dir = tmp_path / "restored"
    env = os.environ.copy()
    env["SALES_OUTREACH_DB"] = str(so_db)
    env["SALESAI_RESEARCH_CACHE_DB"] = str(rc_db)
    env["SALESAI_LLM_USAGE_DB"] = str(llm_db)
    env["SALESAI_KNOWLEDGE_DB"] = str(kb_db)
    bm = str(REPO_ROOT / "scripts" / "backup_manager.py")

    r_fb = subprocess.run([sys.executable, bm, "full-backup", "--dest", str(rec_dir / "recovery_sets"), "--json"], cwd=str(REPO_ROOT), env=env, capture_output=True, text=True)
    assert r_fb.returncode == 0, r_fb.stderr + r_fb.stdout
    fb_obj = json.loads(r_fb.stdout)
    assert fb_obj["success"] is True
    assert fb_obj["completeness_status"] == "COMPLETE"
    assert fb_obj["consistency_classification"] == "ONLINE_BEST_EFFORT"
    set_dir = fb_obj["recovery_set_dir"]

    r_ver = subprocess.run([sys.executable, bm, "verify-set", "--set-dir", set_dir, "--json"], cwd=str(REPO_ROOT), env=env, capture_output=True, text=True)
    assert r_ver.returncode == 0, r_ver.stderr + r_ver.stdout
    assert json.loads(r_ver.stdout)["success"] is True

    r_lst = subprocess.run([sys.executable, bm, "list-sets", "--backups-dir", str(rec_dir), "--json"], cwd=str(REPO_ROOT), env=env, capture_output=True, text=True)
    assert r_lst.returncode == 0
    assert len(json.loads(r_lst.stdout)["complete_recovery_sets"]) >= 1

    r_res = subprocess.run([sys.executable, bm, "restore-set", "--set-dir", set_dir, "--dest", str(rest_dir), "--json"], cwd=str(REPO_ROOT), env=env, capture_output=True, text=True)
    assert r_res.returncode == 0, r_res.stderr + r_res.stdout
    assert json.loads(r_res.stdout)["success"] is True


def test_pre06_exact_six_provider_registry_and_fail_closed_admission(tmp_path: Path, monkeypatch):
    """
    PRE-06: Verify exact registered provider identities (gemini, groq, openai, openrouter, cohere, nvidia),
    absence of anthropic/deepseek/mistral, and fail-closed admission even when API keys are present.
    """
    from sales_engine.llm_gateway.provider_governance import (
        ProviderAccountStore,
        ProviderQuotaStore,
        evaluate_pre_dispatch_admission,
    )
    from sales_engine.llm_gateway.six_provider_registry import MODEL_CAPABILITY_CATALOG, SIX_PROVIDER_SPECS

    expected_six = {"gemini", "groq", "openai", "openrouter", "cohere", "nvidia"}
    assert set(SIX_PROVIDER_SPECS.keys()) == expected_six
    for forbidden in ("anthropic", "deepseek", "mistral"):
        assert forbidden not in SIX_PROVIDER_SPECS

    rc_db = tmp_path / "rc_pre06.sqlite3"
    acct_store = ProviderAccountStore(db_path=rc_db)
    quota_store = ProviderQuotaStore(db_path=rc_db)

    # Set synthetic env keys for all 6 providers — credentials MUST NOT imply authorization!
    for spec in SIX_PROVIDER_SPECS.values():
        monkeypatch.setenv(spec.env_var, "synthetic_test_key_only")

    for pid in sorted(expected_six):
        cfg = acct_store.get_effective_config(pid)
        assert cfg.usage_policy == "DISABLED"
        assert cfg.entitlement_verified is False
        model_id = next(m.model_id for m in MODEL_CAPABILITY_CATALOG.values() if m.provider_id == pid)
        adm = evaluate_pre_dispatch_admission(
            provider_id=pid,
            model_id=model_id,
            account_cfg=cfg,
            serialized_input_chars=1000,
            max_output_tokens=500,
            quota_store=quota_store,
            company_available_micro_usd=100_000,
            has_blocking_uncertain_attempt=False,
            allow_mock_unverified=False,
        )
        assert adm["admitted"] is False, f"Provider {pid} must fail closed when unconfigured/disabled"
