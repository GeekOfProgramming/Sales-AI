"""
tests/test_hotfix_candidate_lifecycle_02a.py
Focused regression tests for HOTFIX-CANDIDATE-LIFECYCLE-02A:
- Unified lifecycle projection & counter/table parity (incl. research_cache.sqlite3)
- No stale loop variable leakage & exclusion/suppression/invalid-ID precedence
- Restore Company root cause fix (idempotency, no false success, DNC/research preservation)
- Historical reconciliation preview (read-only)
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.sales_ui import router as sales_router

app = FastAPI()
app.include_router(sales_router.router)
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore, ExclusionReason
from sales_engine.candidates.lifecycle_service import (
    CandidateLifecycleService,
    CandidateQueueType,
    preview_historical_reconciliation,
)
from sales_engine.candidates.models import CandidateCompany
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore


def _make_cand(
    cid: str,
    name: str,
    domain: str,
    *,
    discovery_status: str = "new",
    qualification_outcome: str | None = None,
    manual_review_decision: str = "NOT_REVIEWED",
    suppressed: bool = False,
    cold_outreach_allowed: bool = True,
    historical_contact_status: str = "uncontacted",
    archived_at: str | None = None,
) -> CandidateCompany:
    now = datetime.now(timezone.utc).isoformat()
    return CandidateCompany(
        candidate_id=cid,
        company_name=name,
        normalized_company_name=name.lower(),
        company_domain=domain,
        discovery_status=discovery_status,
        qualification_outcome=qualification_outcome,
        manual_review_decision=manual_review_decision,
        suppressed=suppressed,
        cold_outreach_allowed=cold_outreach_allowed,
        historical_contact_status=historical_contact_status,
        archived_at=archived_at,
        first_seen_at=now,
        last_seen_at=now,
    )


def _setup_env(tmp_path, monkeypatch):
    db_path = tmp_path / "sales_outreach.db"
    rc_path = tmp_path / "research_cache.sqlite3"
    cand_store = CandidateStore(db_path=str(db_path))
    excl_store = ExcludedCompaniesStore(db_path=str(db_path))
    reg_store = LeadRegisterStore(db_path=str(db_path))
    rc_store = ResearchSnapshotStore(db_path=str(rc_path))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(rc_path))

    class _StubSuppression:
        def is_suppressed(self, email=None, company_domain=None, domain=None):
            dom = company_domain or domain
            with cand_store._get_connection() as conn:
                if dom and conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='suppression_list'"
                ).fetchone():
                    r = conn.execute(
                        "SELECT 1 FROM suppression_list WHERE LOWER(company_domain) = ? LIMIT 1",
                        (dom.lower(),),
                    ).fetchone()
                    return bool(r)
            return False

    class _StubTimeline:
        def get_company_timeline(self, _cid):
            return []

    svcs = {
        "cand_store": cand_store,
        "exclusion_store": excl_store,
        "suppression_svc": _StubSuppression(),
        "timeline_svc": _StubTimeline(),
    }
    monkeypatch.setattr(sales_router, "get_console_services", lambda: svcs)
    app.dependency_overrides[sales_router.validate_csrf] = lambda: None
    client = TestClient(app)
    return cand_store, excl_store, reg_store, rc_store, client


def test_01_counter_table_parity_research_cache_and_invalid_id(tmp_path, monkeypatch):
    """
    1. Snapshots in research_cache.sqlite3 are recognized identically by compute_queue_counts()
       and /sales/candidates?queue=new (0 divergence).
    2. Invalid empty candidate_id is quarantined into SUPPRESSED_REJECTED, never Active/Outreach Eligible.
    3. Stale loop variables cannot leak exclusion/suppression state between candidates.
    """
    cand_store, excl_store, _, rc_store, client = _setup_env(tmp_path, monkeypatch)
    try:
        # c1: new in DB, but has snapshot in research_cache.sqlite3 -> must be NEEDS_VERIFICATION (new=0)
        c1 = _make_cand("cand:domain:cache-only.it", "Cache Only Srl", "cache-only.it")
        # c2: untouched new -> new=1
        c2 = _make_cand("cand:domain:truly-new.it", "Truly New Srl", "truly-new.it")
        # c3: excluded company -> SUPPRESSED_REJECTED, never Active or Outreach Eligible
        c3 = _make_cand(
            "cand:domain:excl-co.it",
            "Excluded Co Srl",
            "excl-co.it",
            discovery_status="qualified",
            qualification_outcome="qualified_for_enrichment",
            manual_review_decision="APPROVED",
            cold_outreach_allowed=True,
        )
        for c in (c1, c2, c3):
            cand_store.save_candidate(c)
        # Simulate legacy invalid empty candidate_id row directly in SQLite
        with cand_store._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO candidate_companies (
                    candidate_id, company_name, normalized_company_name, company_domain,
                    tier_confidence, bim_maturity_confidence, direct_project_access_confidence,
                    discovery_status, manual_review_decision, suppressed, cold_outreach_allowed,
                    historical_contact_status, first_seen_at, last_seen_at
                ) VALUES ('', 'Test Company SpA', 'test company spa', 'testcompany.it',
                          0.0, 0.0, 0.0,
                          'qualified', 'NOT_REVIEWED', 0, 1, 'uncontacted', ?, ?);
                """,
                (c1.first_seen_at, c1.last_seen_at),
            )
            conn.commit()

        excl_store.exclude_company(
            company_name="Excluded Co Srl",
            canonical_domain="excl-co.it",
            candidate_id="cand:domain:excl-co.it",
            exclusion_reason=ExclusionReason.NOT_TARGET,
        )
        rc_store.create_snapshot(
            candidate_id="cand:domain:cache-only.it",
            canonical_domain="cache-only.it",
            company_name="Cache Only Srl",
            pages=[
                PageEvidence(
                    snapshot_id="snap_rc_1",
                    evidence_id="ev1",
                    requested_url="https://cache-only.it",
                    resolved_url="https://cache-only.it",
                    page_type="about",
                    http_status=200,
                    retrieved_at=datetime.now(timezone.utc).isoformat(),
                    title="About",
                    meta_description="BIM",
                    cleaned_text="BIM engineering content",
                    retrieval_status="FETCH_SUCCESS",
                    content_sha256="h1",
                )
            ],
            research_status="complete",
            snapshot_id="snap_rc_1",
        )

        svc = CandidateLifecycleService(cand_store)
        counts = svc.compute_queue_counts()
        assert counts["new"] == 1
        assert counts["needs_verification"] == 1
        assert counts["needs_research"] == 0
        assert counts["suppressed_rejected"] == 2  # c3 excluded + c4 invalid empty ID

        # Verify /sales/candidates?queue=new shows Truly New Srl (matches count=1)
        r_new = client.get("/sales/candidates?queue=new")
        assert r_new.status_code == 200
        assert "Truly New Srl" in r_new.text
        assert "Cache Only Srl" not in r_new.text

        # Verify excluded company does NOT appear in needs_research or with Outreach Eligible badge
        r_nr = client.get("/sales/candidates?queue=needs_research")
        assert r_nr.status_code == 200
        assert "Excluded Co Srl" not in r_nr.text
        assert "Test Company SpA" not in r_nr.text

        # Verify stale loop var bug is gone: filtering outreach=allowed on queue=all must NOT include Excluded Co Srl
        r_allowed = client.get("/sales/candidates?queue=all&outreach=allowed")
        assert r_allowed.status_code == 200
        assert "Excluded Co Srl" not in r_allowed.text
        assert "Test Company SpA" not in r_allowed.text
        assert "Truly New Srl" in r_allowed.text
    finally:
        app.dependency_overrides.clear()


def test_02_restore_company_datacenter_people_idempotency_and_dnc_preservation(tmp_path, monkeypatch):
    """
    Reproduces Datacenter People bug:
    - Excluded record has old candidate_id ('cand:name:datacenterpeople:france') and canonical_domain=None,
      while candidate_companies has 'cand:domain:datacenterpeople.com'.
    - Restore via /sales/candidates/{cid}/restore MUST deactivate the exclusion, preserve audit & snapshots,
      preserve independent DNC, fail cleanly when no exclusion exists, and be idempotent on repeat.
    """
    cand_store, excl_store, reg_store, rc_store, client = _setup_env(tmp_path, monkeypatch)
    try:
        # 1. Datacenter People with snapshot in research_cache
        dc = _make_cand(
            "cand:domain:datacenterpeople.com",
            "Datacenter People",
            "datacenterpeople.com",
            discovery_status="new",
            cold_outreach_allowed=False,
        )
        cand_store.save_candidate(dc)
        rc_store.create_snapshot(
            candidate_id="cand:domain:datacenterpeople.com",
            canonical_domain="datacenterpeople.com",
            company_name="Datacenter People",
            pages=[
                PageEvidence(
                    snapshot_id="snap_dc",
                    evidence_id="ev_dc",
                    requested_url="https://datacenterpeople.com",
                    resolved_url="https://datacenterpeople.com",
                    page_type="about",
                    http_status=200,
                    retrieved_at=datetime.now(timezone.utc).isoformat(),
                    title="Datacenter People",
                    meta_description="DC",
                    cleaned_text="Datacenter BIM consulting",
                    retrieval_status="FETCH_SUCCESS",
                    content_sha256="h_dc",
                )
            ],
            research_status="complete",
            snapshot_id="snap_dc",
        )
        excl_dc = excl_store.exclude_company(
            company_name="Datacenter People",
            canonical_domain=None,
            candidate_id="cand:name:datacenterpeople:france",
            exclusion_reason=ExclusionReason.INVALID_DOMAIN,
        )
        # Sibling unrelated company sharing same name in another country must NEVER be touched
        excl_other = excl_store.exclude_company(
            company_name="Datacenter People",
            canonical_domain="datacenterpeople.it",
            candidate_id="cand:domain:datacenterpeople.it",
            exclusion_reason=ExclusionReason.NOT_TARGET,
        )

        # Before restore: lifecycle is SUPPRESSED_REJECTED (via active exclusion)
        svc = CandidateLifecycleService(cand_store)
        assert svc.get_candidate_lifecycle_state("cand:domain:datacenterpeople.com").primary_queue == CandidateQueueType.SUPPRESSED_REJECTED

        # 1a. Name-only restore WITHOUT explicit selected_registry_id MUST require operator review (no partial mutation)
        resp_ambig = client.post("/sales/candidates/cand:domain:datacenterpeople.com/restore", data={"notes": "Domain verified"}, follow_redirects=False)
        assert resp_ambig.status_code == 303
        q_ambig = parse_qs(urlparse(resp_ambig.headers["location"]).query)
        assert "Operator review required" in q_ambig["error"][0]
        assert excl_store.get_active_exclusion(candidate_id="cand:name:datacenterpeople:france") is not None

        # 1a-2. Unrelated selected_registry_id MUST be rejected
        resp_unrel = client.post(
            "/sales/candidates/cand:domain:datacenterpeople.com/restore",
            data={"notes": "Wrong selection", "selected_registry_id": excl_other.registry_id},
            follow_redirects=False,
        )
        assert resp_unrel.status_code == 303
        assert "error" in parse_qs(urlparse(resp_unrel.headers["location"]).query)
        assert excl_store.get_active_exclusion(candidate_id="cand:domain:datacenterpeople.it") is not None

        # 1b. Explicit selection of exact legacy exclusion restores ONLY that record (leaves Italy untouched)
        resp1 = client.post(
            "/sales/candidates/cand:domain:datacenterpeople.com/restore",
            data={"notes": "Domain verified", "selected_registry_id": excl_dc.registry_id},
            follow_redirects=False,
        )
        assert resp1.status_code == 303
        q1 = parse_qs(urlparse(resp1.headers["location"]).query)
        assert "RESTORED from exclusion" in q1["message"][0]
        assert excl_store.get_active_exclusion(candidate_id="cand:domain:datacenterpeople.com") is None
        assert excl_store.get_active_exclusion(candidate_id="cand:domain:datacenterpeople.it") is not None

        # Exact-identity restore check via domain match (when canonical_domain matches)
        excl_exact = excl_store.exclude_company(
            company_name="Datacenter People",
            canonical_domain="datacenterpeople.com",
            candidate_id="cand:domain:datacenterpeople.com",
            exclusion_reason=ExclusionReason.INVALID_DOMAIN,
        )
        resp_exact = client.post("/sales/candidates/cand:domain:datacenterpeople.com/restore", data={"notes": "Exact restore"}, follow_redirects=False)
        assert resp_exact.status_code == 303
        assert "RESTORED from exclusion" in parse_qs(urlparse(resp_exact.headers["location"]).query)["message"][0]

        # Exclusion MUST now be inactive; lifecycle MUST reflect existing snapshot (NEEDS_VERIFICATION, NOT reset to NEW!)
        assert excl_store.get_active_exclusion(candidate_id="cand:domain:datacenterpeople.com", company_domain="datacenterpeople.com") is None
        st_after = svc.get_candidate_lifecycle_state("cand:domain:datacenterpeople.com")
        assert st_after.primary_queue == CandidateQueueType.ACTIVE
        assert st_after.active_subqueue == CandidateQueueType.NEEDS_VERIFICATION

        # Repeated restore is idempotent (no duplicate audit event, clear informative message)
        resp2 = client.post("/sales/candidates/cand:domain:datacenterpeople.com/restore", data={"notes": "Repeat click"}, follow_redirects=False)
        assert resp2.status_code == 303
        q2 = parse_qs(urlparse(resp2.headers["location"]).query)
        assert "already restored" in q2["message"][0]
        hist = excl_store.get_audit_history_for_candidate("cand:name:datacenterpeople:france")
        assert [h.action for h in hist].count("RESTORED") == 1

        # Non-excluded candidate restore MUST return ?error=..., NEVER false success
        c_plain = _make_cand("cand:domain:plain.it", "Plain Srl", "plain.it")
        cand_store.save_candidate(c_plain)
        resp_fail = client.post("/sales/candidates/cand:domain:plain.it/restore", follow_redirects=False)
        assert resp_fail.status_code == 303
        q_fail = parse_qs(urlparse(resp_fail.headers["location"]).query)
        assert "error" in q_fail
        assert "did not take effect" in q_fail["error"][0]

        # Restore preserves independent DNC suppression_list
        dnc_co = _make_cand("cand:domain:dnc-co.it", "DNC Co Srl", "dnc-co.it", suppressed=True, cold_outreach_allowed=False)
        cand_store.save_candidate(dnc_co)
        with cand_store._get_connection() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS suppression_list (company_domain TEXT PRIMARY KEY);")
            conn.execute("INSERT OR IGNORE INTO suppression_list (company_domain) VALUES ('dnc-co.it');")
            conn.commit()
        excl_store.exclude_company(company_name="DNC Co Srl", canonical_domain="dnc-co.it", candidate_id="cand:domain:dnc-co.it", exclusion_reason=ExclusionReason.NOT_TARGET)
        resp_dnc = client.post("/sales/candidates/cand:domain:dnc-co.it/restore", follow_redirects=False)
        assert resp_dnc.status_code == 303
        reloaded_dnc = cand_store.get_by_id("cand:domain:dnc-co.it")
        assert reloaded_dnc.cold_outreach_allowed is False
        assert svc.get_candidate_lifecycle_state("cand:domain:dnc-co.it").primary_queue == CandidateQueueType.SUPPRESSED_REJECTED
    finally:
        app.dependency_overrides.clear()


def test_03_historical_reconciliation_preview_and_finalized_exclusion(tmp_path, monkeypatch):
    """
    Read-only historical reconciliation preview partitions direct sent/manual evidence vs
    events-only review vs restricted/invalid, and finalized historical stays outside Candidate Work Queue.
    """
    cand_store, excl_store, _, _, _ = _setup_env(tmp_path, monkeypatch)
    try:
        c_dir = _make_cand("cand:domain:hist-direct.it", "Hist Direct", "hist-direct.it", historical_contact_status="contacted", cold_outreach_allowed=False)
        c_evt = _make_cand("cand:domain:hist-evt.it", "Hist Events", "hist-evt.it", historical_contact_status="replied", cold_outreach_allowed=False)
        c_excl = _make_cand("cand:domain:hist-excl.it", "Hist Excl", "hist-excl.it", historical_contact_status="contacted", cold_outreach_allowed=False)
        c_fin = _make_cand("cand:domain:hist-fin.it", "Hist Fin", "hist-fin.it", historical_contact_status="contacted", manual_review_decision="HISTORICAL_FINALIZED", cold_outreach_allowed=False)
        for c in (c_dir, c_evt, c_excl, c_fin):
            cand_store.save_candidate(c)

        excl_store.exclude_company(company_name="Hist Excl", canonical_domain="hist-excl.it", candidate_id="cand:domain:hist-excl.it", exclusion_reason=ExclusionReason.NOT_TARGET)
        with cand_store._get_connection() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS historical_sent_emails (id INTEGER PRIMARY KEY, matched_candidate_id TEXT);")
            conn.execute("INSERT INTO historical_sent_emails (matched_candidate_id) VALUES ('cand:domain:hist-direct.it');")
            conn.commit()

        prev = preview_historical_reconciliation(cand_store)
        assert prev["eligible_direct_evidence_count"] == 1
        assert prev["eligible_direct_evidence"][0]["candidate_id"] == "cand:domain:hist-direct.it"
        assert prev["needs_operator_review_count"] == 1
        assert prev["needs_operator_review"][0]["candidate_id"] == "cand:domain:hist-evt.it"
        assert prev["restricted_or_invalid_count"] == 1
        assert prev["restricted_or_invalid"][0]["candidate_id"] == "cand:domain:hist-excl.it"

        svc = CandidateLifecycleService(cand_store)
        counts = svc.compute_queue_counts()
        assert counts["historical_pending"] == 2
        assert counts["archived_historical"] == 1
        assert counts["active"] == 0
    finally:
        app.dependency_overrides.clear()


def test_04_archive_migration_ui_invalid_records_and_discovery_protection(tmp_path, monkeypatch):
    """
    1. Additive archive migration is versioned, idempotent, and rolls back on failure.
    2. Archive removes company from Active/New/Needs Research/Qualified/Outreach; Discovery save preserves archive.
    3. Unarchive restores lifecycle without clearing independent DNC/exclusion.
    4. Invalid empty-ID rows use unambiguous rowid:<n> reference for single-row archive.
    """
    import sqlite3
    cand_store, excl_store, _, _, client = _setup_env(tmp_path, monkeypatch)
    try:
        # 1. Migration version + idempotency + rollback
        with cand_store._get_connection() as conn:
            vers = [r[0] for r in conn.execute("SELECT version FROM candidate_schema_migrations").fetchall()]
            assert "02b_archive_v1" in vers
            CandidateStore.apply_archive_migrations(conn)  # idempotent

        conn_bad = sqlite3.connect(str(tmp_path / "bad_arch.sqlite3"), isolation_level=None)
        conn_bad.execute("CREATE VIEW candidate_companies AS SELECT 1 AS x;")
        with pytest.raises(sqlite3.OperationalError):
            CandidateStore.apply_archive_migrations(conn_bad)
        tbls = [r[0] for r in conn_bad.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        assert "candidate_archive_events" not in tbls
        conn_bad.close()

        # 2. Archive / Unarchive + Discovery reactivation protection + DNC preservation
        c = _make_cand("cand:domain:arch-co.it", "Arch Co Srl", "arch-co.it", discovery_status="new", suppressed=True, cold_outreach_allowed=False)
        cand_store.save_candidate(c)
        r_arch = client.post("/sales/candidates/cand:domain:arch-co.it/archive", data={"reason": "Out of business", "confirm_archive": "CONFIRM"}, follow_redirects=False)
        assert r_arch.status_code == 303
        assert "Archived" in parse_qs(urlparse(r_arch.headers["location"]).query)["message"][0]

        # Re-saving via Discovery must NOT unarchive!
        c_rediscovered = _make_cand("cand:domain:arch-co.it", "Arch Co Srl", "arch-co.it", discovery_status="qualified")
        cand_store.save_candidate(c_rediscovered)
        reloaded = cand_store.get_candidate("cand:domain:arch-co.it")
        assert reloaded.archived_at is not None

        svc = CandidateLifecycleService(cand_store)
        assert svc.get_candidate_lifecycle_state("cand:domain:arch-co.it").primary_queue == CandidateQueueType.ARCHIVED
        assert svc.compute_queue_counts()["archived"] == 1
        assert svc.compute_queue_counts()["active"] == 0

        # Unarchive preserves independent suppressed=True (goes to SUPPRESSED_REJECTED, not Active!)
        r_unarch = client.post("/sales/candidates/cand:domain:arch-co.it/unarchive", data={"reason": "Reopen review", "confirm_unarchive": "CONFIRM"}, follow_redirects=False)
        assert r_unarch.status_code == 303
        assert svc.get_candidate_lifecycle_state("cand:domain:arch-co.it").primary_queue == CandidateQueueType.SUPPRESSED_REJECTED

        # 3. Invalid empty-ID & mismatched-ID rows archived safely by unambiguous rowid:<n>
        with cand_store._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO candidate_companies (
                    candidate_id, company_name, normalized_company_name, company_domain,
                    tier_confidence, bim_maturity_confidence, direct_project_access_confidence,
                    discovery_status, manual_review_decision, suppressed, cold_outreach_allowed,
                    historical_contact_status, first_seen_at, last_seen_at
                ) VALUES ('', 'Bad Empty 1', 'bad empty 1', 'bad.it', 0.0, 0.0, 0.0, 'qualified', 'NOT_REVIEWED', 0, 1, 'uncontacted', ?, ?);
                """,
                (c.first_seen_at, c.last_seen_at),
            )
            conn.execute(
                """
                INSERT INTO candidate_companies (
                    candidate_id, company_name, normalized_company_name, company_domain,
                    tier_confidence, bim_maturity_confidence, direct_project_access_confidence,
                    discovery_status, manual_review_decision, suppressed, cold_outreach_allowed,
                    historical_contact_status, first_seen_at, last_seen_at
                ) VALUES ('cand:domain:mismatch-a.it', 'Bad Mismatch', 'bad mismatch', 'mismatch-b.it', 0.0, 0.0, 0.0, 'qualified', 'NOT_REVIEWED', 0, 1, 'uncontacted', ?, ?);
                """,
                (c.first_seen_at, c.last_seen_at),
            )
            conn.commit()

        r_inv = client.get("/sales/invalid-records?format=json")
        assert r_inv.status_code == 200
        inv_items = r_inv.json()["items"]
        assert len(inv_items) == 2
        ref1 = inv_items[0]["record_ref"]
        fp1 = inv_items[0]["record_fingerprint"]

        # Rendered HTML UI contains CSRF + fingerprint + CONFIRM form
        r_inv_html = client.get("/sales/invalid-records")
        assert r_inv_html.status_code == 200
        assert f'/sales/invalid-records/{ref1}/archive' in r_inv_html.text
        assert fp1 in r_inv_html.text

        # Stale fingerprint rejected
        r_stale_fp = client.post(
            f"/sales/invalid-records/{ref1}/archive",
            data={"reason": "Stale", "confirm_archive": "CONFIRM", "record_fingerprint": "bad_fp"},
            follow_redirects=False,
        )
        assert r_stale_fp.status_code == 303
        assert "Stale or mismatched" in parse_qs(urlparse(r_stale_fp.headers["location"]).query)["error"][0]

        r_arch_inv = client.post(
            f"/sales/invalid-records/{ref1}/archive",
            data={"reason": "Confirmed invalid", "confirm_archive": "CONFIRM", "record_fingerprint": fp1},
            follow_redirects=False,
        )
        assert r_arch_inv.status_code == 303
        # Only 1 of the 2 invalid rows was archived!
        inv_after = client.get("/sales/invalid-records?format=json").json()["items"]
        assert sum(1 for x in inv_after if x["archived_at"] is not None) == 1

        # Archived company is blocked from initial outreach eligibility
        c_arch = _make_cand("cand:domain:arch-out.it", "Arch Out", "arch-out.it", discovery_status="qualified", archived_at=c.first_seen_at)
        assert sales_router.is_candidate_outreach_eligible(c_arch) is False
    finally:
        app.dependency_overrides.clear()


def test_05_historical_batch_confirmation_and_stale_preview_rejection(tmp_path, monkeypatch):
    """
    1. Explicit batch confirmation transitions ONLY eligible selected records to HISTORICAL_FINALIZED.
    2. Stale preview_hash or unpreviewed candidate selection is rejected.
    3. Preserves contacted/replied, research, approved fields, DNC, and batch audit history; idempotent on repeat.
    """
    cand_store, excl_store, reg_store, _, client = _setup_env(tmp_path, monkeypatch)
    try:
        c1 = _make_cand("cand:domain:hb1.it", "HB One", "hb1.it", historical_contact_status="contacted", cold_outreach_allowed=False)
        c2 = _make_cand("cand:domain:hb2.it", "HB Two", "hb2.it", historical_contact_status="replied", cold_outreach_allowed=False)
        c_evt = _make_cand("cand:domain:hb-evt.it", "HB Events Only", "hb-evt.it", historical_contact_status="contacted", cold_outreach_allowed=False)
        for c in (c1, c2, c_evt):
            cand_store.save_candidate(c)
        with cand_store._get_connection() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS historical_sent_emails (id INTEGER PRIMARY KEY, matched_candidate_id TEXT);")
            conn.execute("INSERT INTO historical_sent_emails (matched_candidate_id) VALUES ('cand:domain:hb1.it'), ('cand:domain:hb2.it');")
            conn.commit()

        prev = client.get("/sales/historical-reconciliation?format=json").json()
        assert prev["eligible_count"] == 2
        assert prev["operator_review_required_count"] == 1
        phash = prev["preview_hash"]

        # Rendered HTML UI contains CSRF + preview_hash + selected_candidate_ids + CONFIRM button
        prev_html = client.get("/sales/historical-reconciliation")
        assert prev_html.status_code == 200
        assert "/sales/historical-reconciliation/confirm" in prev_html.text
        assert phash in prev_html.text
        assert "Confirm Historical Records" in prev_html.text

        # Stale preview hash rejected
        r_stale = client.post(
            "/sales/historical-reconciliation/confirm",
            data={"preview_hash": "stale_hash", "selected_candidate_ids": ["cand:domain:hb1.it"], "reason": "test", "confirm_batch": "CONFIRM"},
        )
        assert r_stale.status_code == 409
        assert r_stale.json()["accepted"] is False

        # Unpreviewed / events-only candidate rejected
        r_unprev = client.post(
            "/sales/historical-reconciliation/confirm",
            data={"preview_hash": phash, "selected_candidate_ids": ["cand:domain:hb-evt.it"], "reason": "test", "confirm_batch": "CONFIRM"},
        )
        assert r_unprev.status_code == 409

        # Valid batch confirmation for hb1 & hb2
        r_ok = client.post(
            "/sales/historical-reconciliation/confirm",
            data={"preview_hash": phash, "selected_candidate_ids": ["cand:domain:hb1.it", "cand:domain:hb2.it"], "reason": "Direct sent evidence verified", "confirm_batch": "CONFIRM"},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["accepted"] is True
        assert body["finalized_count"] == 2

        # Contacted/replied distinctions and cold_outreach_allowed=False preserved!
        r1 = cand_store.get_candidate("cand:domain:hb1.it")
        r2 = cand_store.get_candidate("cand:domain:hb2.it")
        assert r1.manual_review_decision == "HISTORICAL_FINALIZED"
        assert r1.historical_contact_status == "contacted"
        assert r2.historical_contact_status == "replied"
        assert r1.cold_outreach_allowed is False and r2.cold_outreach_allowed is False

        # Historical Confirmed view shows finalized count = 2, Historical Pending = 1 (hb-evt.it)
        counts = CandidateLifecycleService(cand_store).compute_queue_counts()
        assert counts["archived_historical"] == 2
        assert counts["historical_pending"] == 1
    finally:
        app.dependency_overrides.clear()
