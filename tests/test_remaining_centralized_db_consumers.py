"""
tests/test_remaining_centralized_db_consumers.py
DB-FINAL-B4B focused contract & synthetic integration tests for remaining DB consumers:
- sales_engine/candidates/backup_engine.py & scripts/backup_manager.py
- sales_engine/candidates/classifier.py
- backend/sales_ui/router.py direct Mail-Ops routes

Covers explicit centralized opt-in, canonical path propagation, conflict/protected-root/
memory/unsafe-path rejection before side effects, source-vs-destination backup separation,
real synthetic SQLite backup & disposable restore verification, classifier suppression &
zero-LLM safety, and Mail-Ops internal resolution boundary & HTTP isolation.

Zero operational database access, zero operational backups/restores, zero live LLM/IMAP/SMTP,
zero DPAPI access.
"""

from __future__ import annotations

import ast
import inspect
import os
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import backend.sales_ui.router as router_mod
from backend.db_path import BackendDbMode
from sales_engine.candidates import backup_engine, classifier
from sales_engine.candidates.models import (
    BIMMaturity,
    CandidateCompany,
    CompanyTier,
    MarketEvidence,
    QualificationOutcome,
)
from sales_engine.db_resolver import (
    _DEFAULT_REPO_ROOT,
    DatabaseConfigurationConflictError,
    DatabaseResolutionError,
    ProtectedDatabasePathError,
    ResolutionPolicy,
)
from sales_engine.discovery_v2.bridges import Phase9AuthorityBridge, SuppressionLookupError
from sales_engine.discovery_v2.db_path import DiscoveryDbMode
from sales_engine.sending.review_store import ReviewStore
from sales_engine.sending.suppression_store import SuppressionStore
from scripts import backup_manager


def _clear_db_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("SALES_OUTREACH_DB", "SALESAI_DB_PATH", "SALESAI_CANDIDATES_DB"):
        monkeypatch.delenv(key, raising=False)


# =============================================================================
# 1. Backup Engine & Backup Manager Contracts
# =============================================================================


@pytest.mark.parametrize(
    "env_key",
    ["SALES_OUTREACH_DB", "SALESAI_DB_PATH", "SALESAI_CANDIDATES_DB"],
)
def test_backup_centralized_source_resolution_and_legacy_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_key: str
) -> None:
    """Backup source resolution supports explicit CENTRALIZED_OPERATIONAL while keeping legacy P-1 default."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    target_db = (tmp_path / f"backup_src_{env_key.lower()}.db").resolve()
    monkeypatch.setenv(env_key, str(target_db))

    resolved = backup_engine.resolve_configured_db_path(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert isinstance(resolved, Path)
    assert resolved == target_db

    # Legacy default (db_mode=None) preserves P-1 repo-root anchored resolution
    legacy = backup_engine.resolve_configured_db_path()
    assert legacy == target_db


def test_backup_conflicts_protected_roots_and_memory_fail_before_mkdir_or_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backup rejects env conflicts, explicit-vs-env conflicts, protected roots, :memory:, and URIs before side effects."""
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = (tmp_path / "bak_a.db").resolve()
    db_b = (tmp_path / "bak_b.db").resolve()
    op_db = fake_op_data / "sales_outreach.db"
    dest_dir = tmp_path / "never_created_backup_dir"

    def _no_side_effects():
        return (
            patch("pathlib.Path.mkdir", side_effect=AssertionError("mkdir must not run")),
            patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run")),
        )

    # 1. Conflicting environment targets
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_a))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_b))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_a))
    p1, p2 = _no_side_effects()
    with p1, p2:
        with pytest.raises(DatabaseConfigurationConflictError):
            backup_engine.create_sqlite_online_backup(
                dest_dir=dest_dir,
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )

    # 2. Explicit source vs environment conflict
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_a))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_a))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_a))
    p1, p2 = _no_side_effects()
    with p1, p2:
        with pytest.raises(DatabaseConfigurationConflictError):
            backup_engine.create_sqlite_online_backup(
                source_db_path=db_b,
                dest_dir=dest_dir,
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )

    # 3. Protected-root rejection (centralized and legacy with protected_roots)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(op_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(op_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(op_db))
    p1, p2 = _no_side_effects()
    with p1, p2:
        for mode in (ResolutionPolicy.CENTRALIZED_OPERATIONAL, None):
            with pytest.raises(ProtectedDatabasePathError):
                backup_engine.create_sqlite_online_backup(
                    dest_dir=dest_dir,
                    db_mode=mode,
                    protected_roots=[fake_op_data],
                )
            with pytest.raises(ProtectedDatabasePathError):
                backup_engine.create_sqlite_online_backup(
                    source_db_path=op_db,
                    dest_dir=dest_dir,
                    db_mode=mode,
                    protected_roots=[fake_op_data],
                )

    # 4. In-memory & unsafe paths rejected before SQLite
    for bad in (":memory:", "file:bad.db?mode=ro", r"\\server\share\bad.db", "   ", ""):
        p1, p2 = _no_side_effects()
        with p1, p2:
            with pytest.raises(DatabaseResolutionError):
                backup_engine.create_sqlite_online_backup(
                    source_db_path=bad,
                    dest_dir=dest_dir,
                    db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                )
    assert not dest_dir.exists()


def test_backup_source_destination_separation_synthetic_integrity_and_disposable_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real synthetic SQLite online backup & disposable restore keep source, destination, and archive paths separate."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    src_db = (tmp_path / "synthetic_primary" / "sales_test.db").resolve()
    src_db.parent.mkdir(parents=True, exist_ok=True)
    dest_dir = (tmp_path / "synthetic_backup_archive_dir").resolve()

    # Create real synthetic SQLite source DB
    con = sqlite3.connect(str(src_db))
    con.execute("CREATE TABLE candidate_companies (id TEXT PRIMARY KEY, name TEXT);")
    con.execute("CREATE TABLE candidate_contacts (id TEXT PRIMARY KEY, email TEXT);")
    con.execute("INSERT INTO candidate_companies VALUES ('c_synth_1', 'Synthetic Engineering S.r.l.');")
    con.execute("INSERT INTO candidate_contacts VALUES ('ct_synth_1', 'info@synthetic.example');")
    con.commit()
    con.close()

    # Point centralized env to synthetic source DB
    monkeypatch.setenv("SALES_OUTREACH_DB", str(src_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(src_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(src_db))

    # Run backup through backup_manager.cmd_backup under CENTRALIZED_OPERATIONAL
    rc = backup_manager.cmd_backup(
        mode="manual",
        dest_dir=dest_dir,
        json_output=True,
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert rc == 0

    backup_files = list(dest_dir.glob("manual_sales_test_backup_*.db"))
    assert len(backup_files) == 1
    backup_file = backup_files[0]

    # Verify primary DB env conflicts do NOT affect backup integrity check or disposable restore verification
    monkeypatch.setenv("SALES_OUTREACH_DB", str(tmp_path / "conflict_x.db"))
    monkeypatch.setenv("SALESAI_DB_PATH", str(tmp_path / "conflict_y.db"))
    status, fk_violations = backup_engine.verify_sqlite_backup_integrity(backup_file)
    assert status == "ok"
    assert fk_violations == []

    restore_res = backup_engine.verify_restore_in_disposable_clone(
        backup_path=backup_file,
        expected_tables=["candidate_companies", "candidate_contacts"],
    )
    assert restore_res["success"] is True
    assert restore_res["integrity_status"] == "ok"
    assert restore_res["restored_counts"]["candidate_companies"] == 1
    assert restore_res["restored_counts"]["candidate_contacts"] == 1
    assert restore_res["count_mismatches"] == {}
    assert Path(restore_res["backup_source"]) == backup_file.resolve()
    # Disposable clone directory was cleaned up and never overwrote primary DB
    assert not Path(restore_res["disposable_db_path"]).exists()
    assert src_db.exists()

    # Special characters in filename (spaces, '#', '%') work safely with percent-encoded RO URI
    special_src = (tmp_path / "synthetic_primary" / "sales db #1 100%.db").resolve()
    con_sp = sqlite3.connect(str(special_src))
    con_sp.execute("CREATE TABLE candidate_companies (id TEXT PRIMARY KEY, name TEXT);")
    con_sp.execute("INSERT INTO candidate_companies VALUES ('c_sp', 'Special Path S.r.l.');")
    con_sp.commit()
    con_sp.close()

    special_dest = (tmp_path / "special_backup_dir").resolve()
    sp_res = backup_engine.create_sqlite_online_backup(
        source_db_path=special_src,
        dest_dir=special_dest,
        mode="manual",
        protected_roots=[fake_op_data],
    )
    assert sp_res.success is True
    assert sp_res.integrity_status == "ok"

    # Protected-root rejection also blocks backup destination targeting protected operational root
    with pytest.raises(ProtectedDatabasePathError):
        backup_engine.create_sqlite_online_backup(
            source_db_path=special_src,
            dest_dir=fake_op_data / "backups",
            mode="manual",
            protected_roots=[fake_op_data],
        )


# =============================================================================
# 2. Classifier & Standalone Suppression Compatibility Contracts
# =============================================================================


def test_standalone_and_injected_suppression_parity_email_domain_distinction_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real synthetic ReviewStore DB proves standalone & injected suppression parity, distinction, and fail-closed checks."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    real_schema_db = (tmp_path / "real_review_suppression.db").resolve()

    # Seed real ReviewStore schema (no scope/value columns!) with BOTH domain and email-only suppression
    rev = ReviewStore(db_path=real_schema_db)
    supp = SuppressionStore(rev)
    supp.add_suppression(
        email="dnc@blocked-corp.example",
        reason="opt_out",
        company_domain="blocked-corp.example",
    )
    supp.add_suppression(
        email="single-optout@mixed-corp.example",
        reason="opt_out",
        company_domain=None,
    )

    monkeypatch.setenv("SALES_OUTREACH_DB", str(real_schema_db))
    monkeypatch.setenv("SALESAI_DB_PATH", str(real_schema_db))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(real_schema_db))

    # 1. Standalone centralized Phase9AuthorityBridge vs injected SuppressionStore produce identical results
    bridge_standalone = Phase9AuthorityBridge(
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    bridge_injected = Phase9AuthorityBridge(
        suppression_store=supp,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )

    for dom, expected in (
        ("blocked-corp.example", True),
        ("BLOCKED-CORP.EXAMPLE", True),
        ("mixed-corp.example", False),  # email-only suppression MUST NOT suppress entire domain
        ("eligible-firm.example", False),
    ):
        assert bridge_standalone.is_domain_suppressed(dom) is expected
        assert bridge_injected.is_domain_suppressed(dom) is expected

    for addr, expected in (
        ("anyone@blocked-corp.example", True),  # inherited from domain suppression
        ("single-optout@mixed-corp.example", True),  # exact email suppression
        ("colleague@mixed-corp.example", False),  # unrelated email on same domain stays allowed
        ("info@eligible-firm.example", False),
    ):
        assert bridge_standalone.is_email_suppressed(addr) is expected
        assert bridge_injected.is_email_suppressed(addr) is expected

    # 2. Standalone CompanyClassifier (NO injected SuppressionStore!) suppresses blocked candidate and qualifies legitimate one
    clf_standalone = classifier.CompanyClassifier(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(clf_standalone.db_path) == real_schema_db

    suppressed_cand = CandidateCompany(
        candidate_id="cand_blocked_standalone",
        company_name="Blocked Corp S.p.A.",
        company_domain="blocked-corp.example",
        canonical_domain="blocked-corp.example",
        employee_size_hint="300+",
        company_types=["general_contractor"],
    )
    strong_evidence = [
        MarketEvidence(
            evidence_id="ev_1",
            candidate_id="cand_legit_1",
            category="service",
            signal_type="bim_leadership",
            text="ISO 19650 BIM Manager and Revit API digital delivery on rail infrastructure",
        ),
        MarketEvidence(
            evidence_id="ev_2",
            candidate_id="cand_legit_1",
            category="job",
            signal_type="active_hiring",
            text="Actively hiring BIM Coordinator for ongoing hospital infrastructure project",
        ),
    ]
    res_blocked = clf_standalone.qualify(suppressed_cand, evidence=strong_evidence)
    assert res_blocked.outcome == QualificationOutcome.suppressed
    assert res_blocked.cold_outreach_allowed is False
    assert suppressed_cand.suppressed is True

    legit_cand = CandidateCompany(
        candidate_id="cand_legit_1",
        company_name="Eligible Engineering S.p.A.",
        company_domain="eligible-firm.example",
        canonical_domain="eligible-firm.example",
        employee_size_hint="300+",
        project_scale_hint="rail infrastructure",
        company_types=["general_contractor"],
    )
    res_legit = clf_standalone.qualify(legit_cand, evidence=strong_evidence)
    assert res_legit.outcome == QualificationOutcome.qualified_for_enrichment
    assert res_legit.cold_outreach_allowed is True
    assert legit_cand.suppressed is False

    # Email-only suppressed contact's company domain remains eligible at company level
    mixed_cand = CandidateCompany(
        candidate_id="cand_mixed_1",
        company_name="Mixed Corp S.p.A.",
        company_domain="mixed-corp.example",
        canonical_domain="mixed-corp.example",
        employee_size_hint="300+",
        project_scale_hint="rail infrastructure",
        company_types=["general_contractor"],
    )
    res_mixed = clf_standalone.qualify(mixed_cand, evidence=strong_evidence)
    assert res_mixed.outcome == QualificationOutcome.qualified_for_enrichment
    assert res_mixed.cold_outreach_allowed is True

    # 3. Historical (scope, value) schema variant remains supported
    legacy_variant_db = (tmp_path / "historical_scope_schema.db").resolve()
    con_hist = sqlite3.connect(str(legacy_variant_db))
    con_hist.execute(
        "CREATE TABLE suppression_list (id INTEGER PRIMARY KEY, scope TEXT, value TEXT, reason TEXT);"
    )
    con_hist.execute(
        "INSERT INTO suppression_list (scope, value, reason) VALUES ('domain', 'legacy-dnc.example', 'historical');"
    )
    con_hist.execute(
        "INSERT INTO suppression_list (scope, value, reason) VALUES ('email', 'one@legacy-ok.example', 'historical');"
    )
    con_hist.commit()
    con_hist.close()

    _clear_db_env(monkeypatch)
    bridge_hist = Phase9AuthorityBridge(
        db_path=legacy_variant_db,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert bridge_hist.is_domain_suppressed("legacy-dnc.example") is True
    assert bridge_hist.is_domain_suppressed("legacy-ok.example") is False
    assert bridge_hist.is_email_suppressed("one@legacy-ok.example") is True
    assert bridge_hist.is_email_suppressed("two@legacy-ok.example") is False

    # 4. Missing suppression_list table, incompatible schema, and SQL failure FAIL CLOSED under centralized mode
    #    and perform ZERO schema creation
    missing_table_db = (tmp_path / "missing_supp_table.db").resolve()
    con_mt = sqlite3.connect(str(missing_table_db))
    con_mt.execute("CREATE TABLE other_only (id INTEGER PRIMARY KEY);")
    con_mt.commit()
    con_mt.close()

    bridge_mt = Phase9AuthorityBridge(
        db_path=missing_table_db,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with pytest.raises(SuppressionLookupError, match="missing"):
        bridge_mt.is_domain_suppressed("any.example")
    with pytest.raises(SuppressionLookupError, match="missing"):
        bridge_mt.is_email_suppressed("a@any.example")
    # Confirm zero schema creation occurred from lookups
    con_mt_chk = sqlite3.connect(str(missing_table_db))
    tables_mt = {r[0] for r in con_mt_chk.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()}
    con_mt_chk.close()
    assert tables_mt == {"other_only"}

    incompatible_db = (tmp_path / "incompatible_supp_schema.db").resolve()
    con_inc = sqlite3.connect(str(incompatible_db))
    con_inc.execute("CREATE TABLE suppression_list (id INTEGER PRIMARY KEY, note TEXT);")
    con_inc.commit()
    con_inc.close()

    bridge_inc = Phase9AuthorityBridge(
        db_path=incompatible_db,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with pytest.raises(SuppressionLookupError, match="Incompatible"):
        bridge_inc.is_domain_suppressed("any.example")
    with pytest.raises(SuppressionLookupError, match="Incompatible"):
        bridge_inc.is_email_suppressed("a@any.example")

    corrupt_db = (tmp_path / "corrupt_supp.db").resolve()
    corrupt_db.write_bytes(b"not a valid sqlite database payload")
    bridge_corrupt = Phase9AuthorityBridge(
        db_path=corrupt_db,
        db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    with pytest.raises(SuppressionLookupError):
        bridge_corrupt.is_domain_suppressed("any.example")


def test_classifier_centralized_opt_in_explicit_injection_conflicts_and_zero_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CompanyClassifier & qualify_candidate support centralized opt-in, reject conflicts/protected roots, and preserve rules."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = (tmp_path / "clf_a.db").resolve()
    db_b = (tmp_path / "clf_b.db").resolve()
    op_db = fake_op_data / "sales_outreach.db"

    # Seed real synthetic suppression DB
    rev_a = ReviewStore(db_path=db_a)
    supp_a = SuppressionStore(rev_a)
    supp_a.add_suppression(email="stop@suppressed.example", reason="opt_out", company_domain="suppressed.example")

    # 1. Centralized opt-in via ResolutionPolicy resolves canonical target (standalone & with injected SuppressionStore)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_a))
    clf_standalone = classifier.CompanyClassifier(
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(clf_standalone.db_path) == db_a
    assert Path(clf_standalone.suppression_store.db_path) == db_a

    clf = classifier.CompanyClassifier(
        suppression_store=supp_a,
        db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
    )
    assert Path(clf.db_path) == db_a
    assert Path(clf.suppression_store.db_path) == db_a

    # Verify suppression guard works against synthetic DB without any LLM calls
    suppressed_cand = CandidateCompany(
        candidate_id="cand_supp_1",
        company_name="Suppressed Studio S.r.l.",
        company_domain="suppressed.example",
        canonical_domain="suppressed.example",
        legal_form="S.r.l.",
    )
    res_supp = clf.qualify(suppressed_cand)
    assert res_supp.outcome == QualificationOutcome.suppressed
    assert res_supp.cold_outreach_allowed is False
    # P10-REG-003 & P10-REG-004 deterministic rules intact
    assert suppressed_cand.company_tier == CompanyTier.unknown
    assert suppressed_cand.bim_maturity == BIMMaturity.unknown

    # 2. Explicit injected suppression_store is preserved without re-reading conflicting ambient env in default mode
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_b))
    monkeypatch.setenv("SALESAI_DB_PATH", "   ")
    bridge_injected = Phase9AuthorityBridge(db_path=str(db_a))
    clf_injected = classifier.CompanyClassifier(suppression_store=bridge_injected)
    assert clf_injected.suppression_store is bridge_injected
    assert clf_injected.db_path == str(db_a)

    # 3. Conflict rejection BEFORE any SQLite access (never swallowed by legacy except Exception: return None!)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_a))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_b))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_a))
    with patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run on conflict")):
        with pytest.raises(DatabaseConfigurationConflictError):
            classifier.CompanyClassifier(
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            classifier.get_default_suppression_bridge(
                db_mode=DiscoveryDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )
        with pytest.raises(DatabaseConfigurationConflictError):
            classifier.qualify_candidate(
                suppressed_cand,
                db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )

    # 4. Injected suppression_store conflicting with explicit db_path fails closed under centralized mode
    _clear_db_env(monkeypatch)
    with pytest.raises(DatabaseConfigurationConflictError):
        classifier.CompanyClassifier(
            suppression_store=supp_a,
            db_path=db_b,
            db_mode=ResolutionPolicy.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
        )

    # 5. Protected-root rejection (both centralized and legacy with explicit protected_roots)
    with patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run on protected root")):
        for mode in (ResolutionPolicy.CENTRALIZED_OPERATIONAL, None):
            with pytest.raises(ProtectedDatabasePathError):
                classifier.CompanyClassifier(
                    db_path=op_db,
                    db_mode=mode,
                    protected_roots=[fake_op_data],
                )

    # 6. Legacy default behavior preserved (no args -> narrow P-3 ignoring SALESAI_CANDIDATES_DB)
    _clear_db_env(monkeypatch)
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_a))
    clf_default = classifier.CompanyClassifier()
    assert clf_default.db_path == "data/sales_outreach.db"


# =============================================================================
# 3. Direct Mail-Ops Routes Internal Boundary Contracts
# =============================================================================


def test_mail_ops_internal_boundary_centralized_propagation_conflicts_and_legacy_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mail-Ops internal boundary shares canonical DB identity, enforces guards, and keeps LEGACY_P1 default."""
    _clear_db_env(monkeypatch)
    fake_op_data = tmp_path / "Sales-AI" / "SalesAI" / "data"
    db_a = (tmp_path / "mail_ops_a.db").resolve()
    db_b = (tmp_path / "mail_ops_b.db").resolve()
    op_db = fake_op_data / "sales_outreach.db"

    # 1. Centralized opt-in propagates exact canonical DB path to MailboxRepository, OutboundQueueStore, SentReconciliationService
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_a))
    svcs_drafts = router_mod._get_mail_ops_services(
        db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
        protected_roots=[fake_op_data],
        include_queue_store=True,
    )
    assert Path(svcs_drafts["db_path"]) == db_a
    assert Path(svcs_drafts["repo"].db_path) == db_a
    assert Path(svcs_drafts["queue_store"].db_path) == db_a
    # auto_migrate=False & auto_apply_schema=False preserved: DB not created on init
    assert not db_a.exists()

    with patch("sales_engine.sending.sent_reconciliation.SentReconciliationService") as mock_rec_cls:
        svcs_rec = router_mod._get_mail_ops_services(
            db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
            protected_roots=[fake_op_data],
            include_reconciliation=True,
        )
        assert Path(svcs_rec["db_path"]) == db_a
        mock_rec_cls.assert_called_once_with(db_path=str(db_a))

    # 2. Conflicts, explicit-vs-env mismatch, protected roots, :memory:, and unsafe URIs fail BEFORE repository construction
    with (
        patch("sales_engine.inbox.mailbox_repository.MailboxRepository", side_effect=AssertionError("repo must not init")),
        patch("sales_engine.sending.outbound_queue_store.OutboundQueueStore", side_effect=AssertionError("queue must not init")),
        patch("sales_engine.sending.sent_reconciliation.SentReconciliationService", side_effect=AssertionError("rec must not init")),
        patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run")),
    ):
        # Conflicting env
        monkeypatch.setenv("SALES_OUTREACH_DB", str(db_a))
        monkeypatch.setenv("SALESAI_DB_PATH", str(db_b))
        with pytest.raises(DatabaseConfigurationConflictError):
            router_mod._get_mail_ops_services(
                db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
                include_queue_store=True,
            )

        # Explicit vs env conflict
        monkeypatch.setenv("SALESAI_DB_PATH", str(db_a))
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_a))
        with pytest.raises(DatabaseConfigurationConflictError):
            router_mod._get_mail_ops_services(
                db_path=db_b,
                db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL,
                protected_roots=[fake_op_data],
            )

        # Protected-root rejection (both centralized and LEGACY_P1)
        monkeypatch.setenv("SALES_OUTREACH_DB", str(op_db))
        monkeypatch.setenv("SALESAI_DB_PATH", str(op_db))
        monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(op_db))
        for mode in (BackendDbMode.CENTRALIZED_OPERATIONAL, BackendDbMode.LEGACY_P1):
            with pytest.raises(ProtectedDatabasePathError):
                router_mod._get_mail_ops_services(
                    db_mode=mode,
                    protected_roots=[fake_op_data],
                )

        # Unsupported :memory: & unsafe URI rejected
        for bad in (":memory:", "file:bad.db?mode=ro", r"\\server\share\bad.db"):
            monkeypatch.setenv("SALES_OUTREACH_DB", bad)
            monkeypatch.setenv("SALESAI_DB_PATH", bad)
            monkeypatch.setenv("SALESAI_CANDIDATES_DB", bad)
            with pytest.raises(DatabaseResolutionError):
                router_mod._get_mail_ops_services(db_mode=BackendDbMode.CENTRALIZED_OPERATIONAL)

        # Unsupported mode/explicit-path combination rejected
        with pytest.raises(ValueError):
            router_mod._resolve_mail_ops_db_path(db_mode=BackendDbMode.LEGACY_P4)
        with pytest.raises(ValueError):
            router_mod._resolve_mail_ops_db_path(db_path=db_a, db_mode=BackendDbMode.LEGACY_P1)

    # 3. Legacy LEGACY_P1 default preserved (P-1 precedence without conflict error)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_a))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_b))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_b))
    assert router_mod._resolve_mail_ops_db_path() == str(db_a)


def test_mail_ops_routes_use_shared_boundary_preserve_auth_and_hide_internal_params() -> None:
    """All direct Mail-Ops routes use the shared internal boundary, keep auth/CSRF guards, and hide DB params."""
    mail_ops_handlers = {
        "mail_operations_view": False,
        "api_candidates_search": True,
        "api_candidate_contacts": True,
        "mail_operations_reconcile_action": True,
        "mail_operations_sync_now_action": True,
        "compose_email_view": True,
        "compose_email_save_action": True,
        "compose_email_duplicate_action": True,
        "compose_email_discard_action": True,
        "drafts_list_view": True,
        "compose_email_schedule_action": True,
        "compose_email_cancel_schedule_action": True,
        "mail_operations_reconcile_sent_endpoint": True,
    }

    router_path = _DEFAULT_REPO_ROOT / "backend" / "sales_ui" / "router.py"
    source = router_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(router_path))

    func_nodes = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in mail_ops_handlers
    }
    assert set(func_nodes.keys()) == set(mail_ops_handlers.keys())

    forbidden_params = {"db_path", "db_mode", "protected_roots"}
    for name, expects_user_dep in mail_ops_handlers.items():
        node = func_nodes[name]
        func_src = ast.unparse(node)
        # No leftover direct resolve_backend_db_path calls inside any Mail-Ops handler
        assert "resolve_backend_db_path(" not in func_src, f"{name} still calls resolve_backend_db_path directly"
        assert (
            "_get_mail_ops_services(" in func_src or "_resolve_mail_ops_db_path(" in func_src
        ), f"{name} does not use shared Mail-Ops DB boundary"

        # Runtime signature check: zero HTTP exposure & preserved auth dependency
        fn = getattr(router_mod, name)
        sig = inspect.signature(fn)
        assert not (set(sig.parameters.keys()) & forbidden_params), f"{name} exposes internal DB params"
        if expects_user_dep:
            assert "user" in sig.parameters, f"{name} missing operator auth dependency"
            assert "require_authenticated_operator" in repr(sig.parameters["user"].default)
