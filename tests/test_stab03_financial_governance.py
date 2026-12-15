"""
Focused regression suite for PHASE-02-STAB-03 (Financial Accounting, Exposure
Consistency, and Central Financial Governance).
Covers requirements A through O using isolated temporary SQLite databases.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
from sales_engine.llm_gateway.contracts import LLMRequest, LLMResponse, ModelTier
from sales_engine.llm_gateway.model_catalog import ModelCandidate, PricingMetadata
from sales_engine.llm_gateway.financial_governance import (
    build_financial_governance_view,
    build_provider_financial_summary,
)
from sales_engine.llm_gateway.provider_governance import (
    ProviderAccountStore,
    ProviderQuotaStore,
    build_admin_providers_view,
    evaluate_pre_dispatch_admission,
)
from sales_engine.research.research_commits import build_research_commits_history
from sales_engine.research.research_store import CompanyAnalysisRecord, PageEvidence, ResearchSnapshotStore


def _setup_dbs(tmp_path: Path, monkeypatch):
    so_db = tmp_path / "sales_outreach.db"
    rc_db = tmp_path / "research_cache.sqlite3"
    llm_db = tmp_path / "llm_usage.db"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(so_db))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(rc_db))
    monkeypatch.setenv("SALESAI_LLM_USAGE_DB", str(llm_db))
    return so_db, rc_db, llm_db


def test_stab03_a_b_c_d_e_f_g_h_i_j_financial_consistency(tmp_path: Path, monkeypatch):
    so_db, rc_db, llm_db = _setup_dbs(tmp_path, monkeypatch)
    snap_store = ResearchSnapshotStore(db_path=rc_db)
    bstore = snap_store.get_budget_store()
    ledger = BudgetLedger(
        db_path=llm_db,
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.0, monthly_limit_usd=15.0, max_request_spend_usd=0.10),
    )
    gem_cand = ModelCandidate(
        candidate_id="gem_c1",
        tier=ModelTier.TIER_1_BUDGET,
        priority=1,
        provider_id="gemini",
        exact_model_id="gemini-3.5-flash-lite",
        enabled=True,
        verified_capabilities={"json_mode": True},
        pricing=PricingMetadata(currency="USD", input_per_1m=0.30, output_per_1m=2.50, effective_date="2026-11-02"),
    )

    cid = "cand:domain:tecnoengineering.com"
    snap_id = "snap_7227cad519bc4ca4"
    page = PageEvidence(
        snapshot_id=snap_id,
        evidence_id="ev_1",
        requested_url="https://tecnoengineering.com/",
        resolved_url="https://tecnoengineering.com/",
        page_type="HOME",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-15T16:45:00Z",
        title="Tecnoengineering",
        meta_description="BIM",
        content_sha256="h_tecno",
        cleaned_text="Tecnoengineering BIM MEP services in Firenze, Italy.",
        extraction_quality_status="USABLE_CONTENT",
    )
    snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain="tecnoengineering.com",
        company_name="Tecnoengineering s.r.l.",
        pages=[page],
        snapshot_id=snap_id,
    )

    # Correlated attempt in both llm_usage.db and research_attempt_reservations (must not double count)
    req1 = LLMRequest(
        task_id="website_extraction",
        prompt="test",
        max_output_tokens=2000,
        model="gemini-3.5-flash-lite",
        request_id="req_1",
    )
    res_conf = ledger.reserve(req1, gem_cand, subtask_id="an_2:c1:a1", declared_input_tokens=4000)
    gid_conf = res_conf.reservation_id
    reconciled = ledger.reconcile_response(
        gid_conf,
        LLMResponse(
            content="{}",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            task_id="website_extraction",
            request_id="req_1",
            input_tokens=3000,
            output_tokens=1000,
        ),
        gem_cand,
    )
    expected_conf_usd = round(reconciled.final_cost_usd, 6)

    # Active reservation in global ledger (B)
    req_act = LLMRequest(
        task_id="website_extraction",
        prompt="test",
        max_output_tokens=1000,
        model="gemini-3.5-flash-lite",
        request_id="req_act",
    )
    res_act = ledger.reserve(req_act, gem_cand, subtask_id="an_act:c1:a1", declared_input_tokens=2000)
    expected_act_usd = round(res_act.reserved_usd, 6)

    # Missing provider attribution in global ledger (F)
    import sqlite3
    with sqlite3.connect(llm_db) as conn:
        conn.execute(
            """
            INSERT INTO llm_reservations (
                reservation_id, request_id, task_id, subtask_id, provider_id, model,
                created_at, updated_at, year_month, date_day, input_tokens_cap, output_tokens_cap,
                reserved_usd, status, pricing_version
            ) VALUES (?, ?, ?, ?, ?, ?, '2026-12-15T10:00:00Z', '2026-12-15T10:00:00Z', '2026-12', '2026-12-15', 100, 100, 0.0005, 'RESERVED', 'UNKNOWN')
            """,
            ("res_unattr", "req_u", "legacy", "sub_u", "", "", ),
        )
        conn.commit()

    # Tecnoengineering research cycle with 9751 micro-USD UNCERTAIN_USAGE (A, I, J)
    cyc = bstore.get_or_create_active_cycle(candidate_id=cid, operator_id="hamid", initial_level="STANDARD")
    _, r_unc, _ = bstore.reserve_attempt(
        attempt_key="an_1:c1:a1",
        cycle_id=cyc.cycle_id,
        analysis_id="an_1",
        candidate_id=cid,
        snapshot_id=snap_id,
        chunk_index=1,
        chunk_hash="c1",
        attempt_number=1,
        provider="gemini",
        model="gemini-3.5-flash-lite",
        authorization_ref="an_1",
        estimated_max_micro_usd=9751,
    )
    bstore.settle_uncertain(r_unc, outcome_reason="TRANSIENT_PROVIDER_UNAVAILABLE")

    _, r_conf, _ = bstore.reserve_attempt(
        attempt_key="an_2:c1:a1",
        cycle_id=cyc.cycle_id,
        analysis_id="an_2",
        candidate_id=cid,
        snapshot_id=snap_id,
        chunk_index=1,
        chunk_hash="c1",
        attempt_number=1,
        provider="gemini",
        model="gemini-3.5-flash-lite",
        authorization_ref="an_2",
        estimated_max_micro_usd=6200,
        global_reservation_id=gid_conf,
    )
    bstore.settle_confirmed(r_conf, confirmed_micro_usd=3400, input_tokens=3000, output_tokens=1000)

    _, r_rel, _ = bstore.reserve_attempt(
        attempt_key="an_2:c1:a2",
        cycle_id=cyc.cycle_id,
        analysis_id="an_2",
        candidate_id=cid,
        snapshot_id=snap_id,
        chunk_index=1,
        chunk_hash="c2",
        attempt_number=1,
        provider="gemini",
        model="gemini-3.5-flash-lite",
        authorization_ref="an_2",
        estimated_max_micro_usd=2000,
    )
    bstore.settle_released(r_rel, outcome_reason="PRE_DISPATCH_ABORT")

    snap_store.save_analysis_record(
        CompanyAnalysisRecord(
            analysis_id="an_1",
            candidate_id=cid,
            snapshot_id=snap_id,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            created_at="2026-12-15T16:45:53Z",
            status="RESEARCH_BUDGET_EXHAUSTED",
            proposed_fields={},
            cycle_id=cyc.cycle_id,
            budget_level="STANDARD",
        )
    )

    # A & J: Research Commits agrees with Durable Research Budget ($0.009751)
    commits_view = build_research_commits_history(candidate_id=cid, snap_store=snap_store)
    an1_commit = next(c for c in commits_view["commits"] if c["analysis_id"] == "an_1")
    assert an1_commit["tokens_and_costs"]["uncertain_exposure_micro_usd"] == 9751
    assert bstore.get_cycle_status(cyc.cycle_id)["unsettled_potential_micro_usd"] == 9751

    # B, C, D, G: Provider Admin is not hardcoded 0.0, does not double-count gid_conf, and actual_billed is UNKNOWN
    acct_store = ProviderAccountStore(rc_db)
    quota_store = ProviderQuotaStore(rc_db)
    admin_view = build_admin_providers_view(
        account_configs=acct_store.get_all_effective_configs(is_draft=False),
        quota_store=quota_store,
        llm_db_path=llm_db,
        sales_db_path=so_db,
    )
    gem = next(p for p in admin_view["providers"] if p["provider_id"] == "gemini")
    sdu = gem["six_dimension_usage"]
    assert sdu["confirmed_tokens"] == 4000  # Not 8000 (D: no double counting)
    assert sdu["paid_equivalent_usd"] == expected_conf_usd
    assert sdu["actual_billed_usd"] is None  # G: confirmed tokens != actual billed cost
    assert sdu["active_reserved_usd"] == expected_act_usd  # B: not hardcoded 0.0
    assert sdu["uncertain_exposure_usd"] == 0.009751  # C: attributed to gemini
    assert admin_view["unattributed_usage"]["active_reserved_usd"] == 0.0005  # F: unattributed visible

    # H: Missing stores report available=False (UNKNOWN / DATA UNAVAILABLE), never 0
    missing_summary = build_provider_financial_summary(
        llm_db_path=tmp_path / "missing_llm.db",
        research_db_path=tmp_path / "missing_rc.db",
        sales_db_path=tmp_path / "missing_so.db",
    )
    assert missing_summary["available"] is False
    assert missing_summary["providers"]["gemini"]["active_reserved_usd"] is None


def test_stab03_k_o_enforcement_matches_ceilings_and_fail_closed(tmp_path: Path, monkeypatch):
    _, rc_db, _ = _setup_dbs(tmp_path, monkeypatch)
    acct_store = ProviderAccountStore(rc_db)
    quota_store = ProviderQuotaStore(rc_db)

    # O: STAB-02 remains fail-closed
    unconf = acct_store.get_effective_config("gemini", is_draft=False)
    adm_unconf = evaluate_pre_dispatch_admission(
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        account_cfg=unconf,
        quota_store=quota_store,
        serialized_input_chars=2000,
        max_output_tokens=500,
    )
    assert adm_unconf["admitted"] is False

    # K: Insufficient company budget (consumed by uncertain exposure) blocks dispatch
    acct_store.save_config(
        provider_id="gemini",
        account_tier="PAID",
        usage_policy="PAID_AUTHORIZED",
        entitlement_verified=True,
        approved_models=["gemini-3.5-flash-lite"],
        quota_rpm=60,
        quota_tpm=1_000_000,
        quota_rpd=1500,
        is_draft=False,
        actor_id="tester",
    )
    cfg = acct_store.get_effective_config("gemini", is_draft=False)
    adm_low = evaluate_pre_dispatch_admission(
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        account_cfg=cfg,
        quota_store=quota_store,
        serialized_input_chars=4000,
        max_output_tokens=1000,
        company_available_micro_usd=249,  # 10_000 - 9751 = 249 micro-USD remaining
    )
    assert adm_low["admitted"] is False


def test_stab03_l_m_n_financial_governance_route_auth_readonly_and_pagination(tmp_path: Path, monkeypatch):
    from tests.support.authenticated_client import open_authenticated_test_client

    so_db, rc_db, llm_db = _setup_dbs(tmp_path, monkeypatch)
    ResearchSnapshotStore(db_path=rc_db)
    ledger = BudgetLedger(
        db_path=llm_db,
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.0, monthly_limit_usd=15.0, max_request_spend_usd=0.10),
    )
    gem_cand = ModelCandidate(
        candidate_id="gem_c1",
        tier=ModelTier.TIER_1_BUDGET,
        priority=1,
        provider_id="gemini",
        exact_model_id="gemini-3.5-flash-lite",
        enabled=True,
        verified_capabilities={"json_mode": True},
        pricing=PricingMetadata(currency="USD", input_per_1m=0.30, output_per_1m=2.50, effective_date="2026-11-02"),
    )
    for i in range(3):
        ledger.reserve(
            LLMRequest(
                task_id="website_extraction",
                prompt="test",
                max_output_tokens=500,
                model="gemini-3.5-flash-lite",
                request_id=f"req_p_{i}",
            ),
            gem_cand,
            subtask_id=f"s_{i}",
            declared_input_tokens=1000,
        )

    # L: Non-admin operator is forbidden (403)
    with open_authenticated_test_client(so_db, role="operator") as op_sess:
        r_op = op_sess.client.get("/sales/admin/financial-governance")
        assert r_op.status_code == 403

    # L, M, N: Admin GET succeeds with 0 mutations, renders sections, and supports pagination/filters
    with open_authenticated_test_client(so_db, role="admin") as adm_sess:
        before_mtime = llm_db.stat().st_mtime_ns
        r_adm = adm_sess.client.get("/sales/admin/financial-governance?page=1&page_size=2&provider=gemini&scope=GLOBAL")
        assert r_adm.status_code == 200
        html = r_adm.text
        assert "Financial Governance" in html
        assert "A. Global Financial Overview" in html
        assert "B. Providers and Models" in html
        assert "C. Companies and Research Cycles" in html
        assert "D. Discovery AI Runs" in html
        assert "E. Attempt History (3)" in html
        assert "Page 1 of 2" in html
        assert llm_db.stat().st_mtime_ns == before_mtime
