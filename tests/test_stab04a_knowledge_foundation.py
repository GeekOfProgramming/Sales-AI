"""
Focused regression suite for PHASE-02-STAB-04A (Knowledge Base Foundation,
Authoritative Catalog Import, and Database Consistency).
Covers requirements A through P using isolated temporary databases.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sales_engine.knowledge import (
    KnowledgeValidationError,
    PybimKnowledgeStore,
    get_knowledge_admin_summary,
    import_pybim_knowledge,
    lookup_service_details,
    resolve_knowledge_db_path,
)
from sales_engine.knowledge.importer import main as importer_cli_main

_REL_KB = REPO_ROOT.parent / "Knowledge-Input"
_ABS_KB = Path(r"C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\Knowledge-Input")
KNOWLEDGE_INPUT_DIR = _REL_KB if _REL_KB.exists() else _ABS_KB
CATALOG_PATH = KNOWLEDGE_INPUT_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
SKILL_PATH = KNOWLEDGE_INPUT_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"


def test_stab04a_a_d_e_f_authoritative_catalog_import_and_counts(tmp_path: Path):
    if not CATALOG_PATH.is_file() or not SKILL_PATH.is_file():
        pytest.skip("Authoritative Knowledge-Input files not present")

    kb_db = tmp_path / "pybim_knowledge.sqlite3"
    snap = import_pybim_knowledge(
        CATALOG_PATH,
        SKILL_PATH,
        db_path=kb_db,
        actor="qa_operator",
        activate_initial=True,
    )
    assert snap.provenance.source_version == "2.5"
    assert len(snap.provenance.sha256_checksum) == 64
    assert len(snap.services) == 62
    assert len(snap.families) == 6
    assert len(snap.cross_cutting_packages) == 3

    from collections import Counter
    counts = Counter(s.commercial_status for s in snap.services)
    assert counts["user_confirmed_ready"] == 34
    assert counts["catalogued_phase1"] == 18
    assert counts["user_confirmed_conditional"] == 10

    # Downstream read contract
    det = lookup_service_details("S1-01", db_path=kb_db)
    assert det is not None
    assert det["catalog_version"] == "2.5"
    assert det["availability_status"] in ("user_confirmed_ready", "catalogued_phase1", "user_confirmed_conditional")


def test_stab04a_b_c_o_p_shared_path_resolution_and_no_sales_outreach_writes(tmp_path: Path, monkeypatch):
    so_db = tmp_path / "sales_outreach.db"
    sqlite3.connect(so_db).close()
    so_mtime_before = so_db.stat().st_mtime_ns

    monkeypatch.delenv("SALESAI_KNOWLEDGE_DB", raising=False)
    monkeypatch.setenv("SALES_OUTREACH_DB", str(so_db))

    resolved = resolve_knowledge_db_path()
    assert resolved == tmp_path / "pybim_knowledge.sqlite3"

    with pytest.raises(ValueError, match="sales_outreach.db"):
        resolve_knowledge_db_path(db_path=so_db)

    if CATALOG_PATH.is_file():
        import_pybim_knowledge(CATALOG_PATH, SKILL_PATH, actor="qa")
        assert (tmp_path / "pybim_knowledge.sqlite3").exists()
        assert so_db.stat().st_mtime_ns == so_mtime_before


def test_stab04a_g_h_i_j_idempotency_conflict_rollback_and_fk(tmp_path: Path):
    if not CATALOG_PATH.is_file() or not SKILL_PATH.is_file():
        pytest.skip("Authoritative Knowledge-Input files not present")

    kb_db = tmp_path / "pybim_knowledge.sqlite3"
    s1 = import_pybim_knowledge(CATALOG_PATH, SKILL_PATH, db_path=kb_db, actor="qa")
    s2 = import_pybim_knowledge(CATALOG_PATH, SKILL_PATH, db_path=kb_db, actor="qa")
    assert s1.snapshot_id == s2.snapshot_id
    assert len(PybimKnowledgeStore(kb_db, init_db=False).list_snapshots()) == 1

    # Conflicting same-version source fails closed when fail_on_same_version_conflict=True
    raw = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    raw["families"][0]["items"][0]["description_fa"] = "Modified conflicting description"
    bad_conflict = tmp_path / "conflict.json"
    bad_conflict.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(KnowledgeValidationError, match="Version conflict"):
        import_pybim_knowledge(
            bad_conflict,
            SKILL_PATH,
            db_path=kb_db,
            actor="qa",
            fail_on_same_version_conflict=True,
        )
    assert PybimKnowledgeStore(kb_db, init_db=False).get_active_snapshot().snapshot_id == s1.snapshot_id

    # Invalid source rolls back without partial writes
    invalid_cat = tmp_path / "invalid.json"
    invalid_cat.write_text('{"schema": "wrong"}', encoding="utf-8")
    with pytest.raises(KnowledgeValidationError):
        import_pybim_knowledge(invalid_cat, SKILL_PATH, db_path=tmp_path / "bad.sqlite3", actor="qa")
    assert not (tmp_path / "bad.sqlite3").exists()

    # FK integrity check
    with sqlite3.connect(kb_db) as conn:
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"

    # CLI dry-run works without writing
    dry_db = tmp_path / "dry.sqlite3"
    rc = importer_cli_main(["--source", str(CATALOG_PATH), "--email-master", str(SKILL_PATH), "--db-path", str(dry_db), "--dry-run"])
    assert rc == 0
    assert not dry_db.exists()


def test_stab04a_k_l_m_n_knowledge_admin_ui_and_readonly(tmp_path: Path, monkeypatch):
    from tests.support.authenticated_client import open_authenticated_test_client

    so_db = tmp_path / "sales_outreach.db"
    kb_db = tmp_path / "pybim_knowledge.sqlite3"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(so_db))
    monkeypatch.setenv("SALESAI_KNOWLEDGE_DB", str(kb_db))

    # K & N: Empty DB reports NOT IMPORTED and GET does not create/mutate DB
    empty_sum = get_knowledge_admin_summary(db_path=kb_db)
    assert empty_sum["imported"] is False
    assert empty_sum["active_version"] == "NOT IMPORTED"

    with open_authenticated_test_client(so_db, role="operator") as op_sess:
        assert op_sess.client.get("/sales/admin/knowledge").status_code == 403

    with open_authenticated_test_client(so_db, role="admin") as adm_sess:
        r_empty = adm_sess.client.get("/sales/admin/knowledge")
        assert r_empty.status_code == 200
        assert "NOT IMPORTED" in r_empty.text
        assert not kb_db.exists()

    if CATALOG_PATH.is_file() and SKILL_PATH.is_file():
        import_pybim_knowledge(CATALOG_PATH, SKILL_PATH, db_path=kb_db, actor="qa")
        mtime_before = kb_db.stat().st_mtime_ns
        with open_authenticated_test_client(so_db, role="admin") as adm_sess:
            r_ok = adm_sess.client.get("/sales/admin/knowledge")
            assert r_ok.status_code == 200
            html = r_ok.text
            assert "S1-01" in html
            assert "user_confirmed_ready" in html
            assert "62" in html
            assert kb_db.stat().st_mtime_ns == mtime_before


def test_stab05c_recovery_admin_knowledge_centralized_runtime_without_sales_outreach_env(
    tmp_path: Path, monkeypatch
):
    """
    Regression for STAB-05C-DEPLOY HTTP 500 on GET /sales/admin/knowledge:
    - Leaves SALES_OUTREACH_DB (and SALESAI_KNOWLEDGE_DB) unset.
    - Boots create_centralized_operational_app() via SALESAI_OPERATIONAL_DB_PATH
      just like start_server.py --centralized-operational --db-path <path>.
    - Verifies unauthorized access remains blocked (303 unauthenticated, 403 operator).
    - Verifies authorized admin gets HTTP 200 with no NameError, resolves the sibling
      pybim_knowledge.sqlite3 path, and performs zero DB creation or writes.
    """
    from fastapi.testclient import TestClient
    from backend.main import create_centralized_operational_app
    from backend.operator_auth import OperatorAuthService
    from sales_engine.candidates.candidate_store import CandidateStore

    for var in (
        "SALES_OUTREACH_DB",
        "SALESAI_DB_PATH",
        "SALESAI_CANDIDATES_DB",
        "SALESAI_KNOWLEDGE_DB",
        "SALESAI_OPERATIONAL_DB_PATH",
    ):
        monkeypatch.delenv(var, raising=False)

    data_dir = tmp_path / "ops_data"
    data_dir.mkdir(parents=True)
    so_db = data_dir / "sales_outreach.db"
    expected_kb_db = data_dir / "pybim_knowledge.sqlite3"
    CandidateStore(db_path=str(so_db))

    auth_svc = OperatorAuthService(db_path=str(so_db))
    auth_svc.create_user("kb_admin", "AdminPass123!@#", role="admin")
    auth_svc.create_user("kb_op", "OpPass123!@#", role="operator")

    monkeypatch.setenv("SALESAI_OPERATIONAL_DB_PATH", str(so_db))
    app = create_centralized_operational_app()

    with TestClient(app) as client:
        # 1. Unauthenticated access must redirect to login
        r_unauth = client.get("/sales/admin/knowledge", follow_redirects=False)
        assert r_unauth.status_code == 303
        assert "/sales/login" in r_unauth.headers.get("location", "")

        # 2. Non-admin operator must be forbidden (403)
        r_login_page = client.get("/sales/login")
        assert r_login_page.status_code == 200
        csrf_op = client.cookies.get("sales_csrf_token")
        assert csrf_op
        r_op_login = client.post(
            "/sales/login",
            data={"username": "kb_op", "password": "OpPass123!@#", "csrf_token": csrf_op},
            headers={"x-csrf-token": csrf_op},
            follow_redirects=False,
        )
        assert r_op_login.status_code == 303
        r_op = client.get("/sales/admin/knowledge", follow_redirects=False)
        assert r_op.status_code == 403

        # 3. Authorized admin gets HTTP 200, correct sibling KB path, and zero writes
        client.cookies.clear()
        r_adm_page = client.get("/sales/login")
        assert r_adm_page.status_code == 200
        csrf_adm = client.cookies.get("sales_csrf_token")
        assert csrf_adm
        r_adm_login = client.post(
            "/sales/login",
            data={"username": "kb_admin", "password": "AdminPass123!@#", "csrf_token": csrf_adm},
            headers={"x-csrf-token": csrf_adm},
            follow_redirects=False,
        )
        assert r_adm_login.status_code == 303
        so_mtime_before = so_db.stat().st_mtime_ns
        r_adm = client.get("/sales/admin/knowledge", follow_redirects=False)
        assert r_adm.status_code == 200
        assert "NOT IMPORTED" in r_adm.text
        assert str(expected_kb_db) in r_adm.text
        assert not expected_kb_db.exists()
        assert so_db.stat().st_mtime_ns == so_mtime_before
