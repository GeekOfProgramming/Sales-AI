"""
Focused regression suite for PHASE-02-STAB-02 (Provider Governance & Account Safety).
All tests use isolated temporary SQLite DBs, synthetic fixtures, and counting mocks.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sales_engine.llm_gateway.provider_governance import (
    AccountTier,
    ProviderAccountStore,
    ProviderQuotaStore,
    UsagePolicy,
    build_admin_providers_view,
    evaluate_pre_dispatch_admission,
)
from sales_engine.llm_gateway.six_provider_registry import (
    ProviderTransport,
    SIX_PROVIDER_SPECS,
    validate_provider_model_admission,
)


def _setup_isolated_env(tmp_path: Path, monkeypatch):
    so_db = tmp_path / "sales_outreach.db"
    rc_db = tmp_path / "research_cache.sqlite3"
    llm_db = tmp_path / "llm_usage.db"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(so_db))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(rc_db))
    monkeypatch.setenv("SALESAI_LLM_USAGE_DB", str(llm_db))
    return so_db, rc_db, llm_db


def test_stab02_a_b_c_empty_config_all_six_fail_closed_and_gemini_blocked(tmp_path: Path):
    rc_db = tmp_path / "research_cache.sqlite3"
    store = ProviderAccountStore(rc_db)
    quota_store = ProviderQuotaStore(rc_db)

    # A & C: Empty provider_account_configs -> all 6 providers UNKNOWN / DISABLED / unverified
    all_cfgs = store.get_all_effective_configs(is_draft=False)
    assert set(all_cfgs.keys()) == set(SIX_PROVIDER_SPECS.keys())
    for pid, cfg in all_cfgs.items():
        assert cfg.account_tier == AccountTier.UNKNOWN
        assert cfg.usage_policy == UsagePolicy.DISABLED
        assert cfg.entitlement_verified is False
        assert cfg.quota.rpm is None
        assert cfg.quota.tpm is None
        assert cfg.quota.rpd is None

    # B: Gemini missing configuration blocks live dispatch (0 physical dispatches)
    adm = evaluate_pre_dispatch_admission(
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        account_cfg=all_cfgs["gemini"],
        quota_store=quota_store,
        serialized_input_chars=4000,
        max_output_tokens=500,
    )
    assert adm["admitted"] is False
    assert "DISABLED" in (adm.get("reason") or "")


def test_stab02_d_e_f_draft_vs_active_separation_and_validation(tmp_path: Path, monkeypatch):
    from tests.support.authenticated_client import open_authenticated_test_client

    so_db, rc_db, _ = _setup_isolated_env(tmp_path, monkeypatch)
    from sales_engine.research.research_store import ResearchSnapshotStore

    snap_store = ResearchSnapshotStore(db_path=rc_db)
    acct_store = ProviderAccountStore(snap_store.db_path)

    # E: Saving a draft does not alter active policy
    ok_d, _ = acct_store.save_config(
        provider_id="gemini",
        account_tier="FREE",
        usage_policy="FREE_ONLY",
        free_only_guaranteed=True,
        entitlement_verified=False,
        quota_rpm=15,
        quota_tpm=250000,
        quota_rpd=500,
        is_draft=True,
        actor_id="tester",
    )
    assert ok_d is True
    active_gemini = acct_store.get_effective_config("gemini", is_draft=False)
    assert active_gemini.account_tier == AccountTier.UNKNOWN
    assert active_gemini.usage_policy == UsagePolicy.DISABLED
    assert active_gemini.entitlement_verified is False

    # D: Draft form displays draft values (15, 250000, 500, unchecked entitlement), not active
    with open_authenticated_test_client(so_db, role="admin") as auth_sess:
        resp = auth_sess.client.get("/sales/admin/ai-providers")
        assert resp.status_code == 200
        html = resp.text
        assert 'value="15"' in html
        assert 'value="250000"' in html
        assert 'value="500"' in html
        # H: Missing output pricing renders UNKNOWN, never $None/1M out
        assert "$None/1M out" not in html
        assert "Output: UNKNOWN" in html

    # F: Incomplete/contradictory active policy applications are rejected and preserve prior active
    ok_bad1, msg1 = acct_store.save_config(
        provider_id="gemini",
        account_tier="PAID",
        usage_policy="PAID_AUTHORIZED",
        entitlement_verified=False,
        quota_rpm=60,
        is_draft=False,
        actor_id="tester",
    )
    assert ok_bad1 is False
    assert "verification" in msg1.lower()

    ok_bad2, msg2 = acct_store.save_config(
        provider_id="gemini",
        account_tier="PAID",
        usage_policy="PAID_AUTHORIZED",
        entitlement_verified=True,
        quota_rpm=None,
        quota_tpm=None,
        quota_rpd=None,
        quota_monthly_requests=None,
        is_draft=False,
        actor_id="tester",
    )
    assert ok_bad2 is False
    assert "quota" in msg2.lower()

    ok_bad3, _ = acct_store.save_config(
        provider_id="gemini",
        account_tier="FREE",
        usage_policy="PAID_AUTHORIZED",
        entitlement_verified=True,
        quota_rpm=15,
        is_draft=False,
        actor_id="tester",
    )
    assert ok_bad3 is False
    assert acct_store.get_effective_config("gemini", is_draft=False).usage_policy == UsagePolicy.DISABLED


def test_stab02_g_valid_synthetic_account_and_i_unsupported_transport(tmp_path: Path):
    rc_db = tmp_path / "research_cache.sqlite3"
    store = ProviderAccountStore(rc_db)
    quota_store = ProviderQuotaStore(rc_db)

    ok, msg = store.save_config(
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
    assert ok is True, msg

    cfg = store.get_effective_config("gemini", is_draft=False)
    adm = evaluate_pre_dispatch_admission(
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        account_cfg=cfg,
        quota_store=quota_store,
        serialized_input_chars=4000,
        max_output_tokens=500,
        company_available_micro_usd=50_000,
    )
    assert adm["admitted"] is True

    # I: Unsupported transport (GEMINI_NATIVE) is rejected
    ok_tr, err_tr, _ = validate_provider_model_admission(
        "gemini",
        "gemini-3.5-flash-lite",
        transport=ProviderTransport.GEMINI_NATIVE,
        allow_mock_unverified=True,
    )
    assert ok_tr is False
    assert "gemini_native" in (err_tr or "").lower()


def test_stab02_h_missing_pricing_blocks_paid_execution(tmp_path: Path):
    rc_db = tmp_path / "research_cache.sqlite3"
    store = ProviderAccountStore(rc_db)
    ok_save, _ = store.save_config(
        provider_id="openai",
        account_tier="PAID",
        usage_policy="PAID_AUTHORIZED",
        entitlement_verified=True,
        approved_models=["gpt-4.1-mini"],
        quota_rpm=10,
        is_draft=False,
        actor_id="tester",
    )
    # Rejected because LIVE_VERIFICATION_PENDING / missing pricing
    assert ok_save is False

    view = build_admin_providers_view(account_configs=store.get_all_effective_configs(is_draft=False))
    oai = next(p for p in view["providers"] if p["provider_id"] == "openai")
    m41 = next(m for m in oai["models"] if m["model_id"] == "gpt-4.1-mini")
    assert m41["input_usd_per_1m"] == 0.40
    assert m41["output_usd_per_1m"] is None


def test_stab02_j_k_l_blocked_requests_zero_dispatches_and_uncertain_preserved(tmp_path: Path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    from sales_engine.discovery_v2.hybrid_discovery import estimate_hybrid_discovery_preflight
    from sales_engine.research.company_analysis_service import execute_company_analysis
    from sales_engine.research.research_budget import ResearchBudgetStore
    from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore
    snap_store = ResearchSnapshotStore()
    cand_id = "cand:domain:example-stab02.it"
    snap_id = "snap_stab02_test"
    page = PageEvidence(
        snapshot_id=snap_id,
        evidence_id="ev_1",
        requested_url="https://example-stab02.it/",
        resolved_url="https://example-stab02.it/",
        page_type="HOME",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-15T00:00:00Z",
        title="Home",
        meta_description="BIM services",
        content_sha256="h1",
        cleaned_text="Example Srl provides Revit BIM coordination and MEP engineering services in Italy.",
        extraction_quality_status="USABLE_CONTENT",
    )
    real_snap = snap_store.create_snapshot(
        candidate_id=cand_id,
        canonical_domain="example-stab02.it",
        company_name="Example Srl",
        pages=[page],
        snapshot_id=snap_id,
    )
    bstore: ResearchBudgetStore = snap_store.get_budget_store()
    cyc = bstore.get_or_create_active_cycle(candidate_id=cand_id, operator_id="tester", initial_level="STANDARD")
    ok_r, res_id, _ = bstore.reserve_attempt(
        attempt_key="an_prev:c1:a1",
        cycle_id=cyc.cycle_id,
        analysis_id="an_prev",
        candidate_id=cand_id,
        snapshot_id=snap_id,
        chunk_index=1,
        chunk_hash="h1",
        attempt_number=1,
        provider="gemini",
        model="gemini-3.5-flash-lite",
        authorization_ref="an_prev",
        estimated_max_micro_usd=9751,
    )
    assert ok_r is True
    bstore.settle_uncertain(res_id, outcome_reason="TRANSIENT_PROVIDER_UNAVAILABLE")

    dispatch_count = 0

    def _counting_http(*args, **kwargs):
        nonlocal dispatch_count
        dispatch_count += 1
        raise AssertionError("HTTP dispatch must not occur when blocked by governance")

    # J & L: Research & Discovery entry points cannot bypass governance -> 0 physical dispatches
    with patch("httpx.Client.post", side_effect=_counting_http):
        preflight = estimate_hybrid_discovery_preflight(
            provider_id="gemini",
            model_id="gemini-3.5-flash-lite",
            db_path=str(snap_store.db_path),
        )
        assert preflight["admitted"] is False
        assert dispatch_count == 0

        res_an = execute_company_analysis(
            snapshot=real_snap,
            candidate_id=cand_id,
            provider_id="gemini",
            model="gemini-3.5-flash-lite",
            snapshot_store=snap_store,
        )
        assert res_an.status == "BLOCKED_GOVERNANCE"
        assert dispatch_count == 0

    # K: Existing uncertain reservation remains unchanged
    status_view = bstore.get_cycle_status(cyc.cycle_id)
    assert status_view["unsettled_potential_micro_usd"] == 9751
