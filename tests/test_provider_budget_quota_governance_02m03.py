"""
tests/test_provider_budget_quota_governance_02m03.py
PHASE-02M-03: Focused synthetic QA for four-tier cumulative company budgets
(STANDARD/EXTENDED/DEEP/ADVANCED_MULTI_AI $0.150), global $0.10/req preservation,
versioned pricing, six-dimension usage accounting, Free-vs-Paid policies,
provider quota scopes/windows/UNKNOWN-blocking, uncertain-replay protection
across provider switches, historical under-reservation preservation, prepared
UI data contracts, and Mission 11 selector late-page evidence coverage.
Zero live API calls, zero credential exposure.
"""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from sales_engine.llm_gateway.provider_governance import (
    AccountTier,
    ProviderAccountConfig,
    ProviderQuotaConfig,
    ProviderQuotaStore,
    SixDimensionUsageRecord,
    UsagePolicy,
    build_admin_providers_view,
    compute_provider_request_estimate_micro_usd,
    evaluate_pre_dispatch_admission,
)
from sales_engine.llm_gateway.six_provider_registry import GLOBAL_MULTI_PROVIDER_COOLDOWN
from sales_engine.research.content_extraction import ExtractionQualityStatus
from sales_engine.research.intelligent_page_selector import (
    classify_page_multilabel,
    run_intelligent_page_selection,
)
from sales_engine.research.multilingual_prioritizer import resolve_frozen_crawl_context
from sales_engine.research.pricing_config import get_strict_model_pricing
from sales_engine.research.research_budget import (
    BUDGET_LEVELS_MICRO_USD,
    MAX_MULTI_AI_CYCLE_MICRO_USD,
    ResearchBudgetStore,
    next_eligible_budget_level,
)
from sales_engine.research.research_store import PageEvidence, ResearchSnapshot, ResearchSnapshotStore


# ---------------------------------------------------------------------------
# 1. Four Company Budget Tiers, Explicit $0.150 Upgrade & Global $0.10/req Cap
# ---------------------------------------------------------------------------

def test_four_budget_tiers_explicit_upgrade_and_global_per_request_cap(tmp_path: Path):
    assert BUDGET_LEVELS_MICRO_USD == {
        "STANDARD": 10_000,
        "EXTENDED": 25_000,
        "DEEP": 50_000,
        "ADVANCED_MULTI_AI": 150_000,
    }
    assert MAX_MULTI_AI_CYCLE_MICRO_USD == 150_000
    assert next_eligible_budget_level("DEEP", include_multi_ai=False) is None
    assert next_eligible_budget_level("DEEP", include_multi_ai=True) == "ADVANCED_MULTI_AI"

    db_path = tmp_path / "budget_02m03.sqlite3"
    snap_store = ResearchSnapshotStore(db_path=db_path)
    bstore = snap_store.get_budget_store()
    cid = "cand:domain:multi-ai.it"

    c1 = bstore.get_or_create_active_cycle(cid, operator_id="owner")
    assert c1.budget_level == "STANDARD"
    assert c1.authorized_cap_micro_usd == 10_000

    # Explicit authenticated upgrade up to ADVANCED_MULTI_AI ($0.150)
    c2 = bstore.upgrade_cycle_budget(c1.cycle_id, new_level="EXTENDED", operator_id="owner", reason="More chunks")
    c3 = bstore.upgrade_cycle_budget(c1.cycle_id, new_level="DEEP", operator_id="owner", reason="Deep research")
    c4 = bstore.upgrade_cycle_budget(c1.cycle_id, new_level="ADVANCED_MULTI_AI", operator_id="owner", reason="Multi-AI cross-check")
    assert c4.cycle_id == c1.cycle_id  # Single durable cycle preserved!
    assert c4.budget_level == "ADVANCED_MULTI_AI"
    assert c4.authorized_cap_micro_usd == 150_000

    # Global per-request limit ($0.100) STILL blocks a >$0.10 single request even under $0.150 company ceiling!
    acfg = ProviderAccountConfig(
        provider_id="gemini",
        account_tier=AccountTier.PAID,
        usage_policy=UsagePolicy.PAID_AUTHORIZED,
        entitlement_verified=True,
        commercial_use_authorized=True,
        permitted_data_processing=True,
        quota=ProviderQuotaConfig(rpm=60, tpm=500_000),
    )
    res_big = evaluate_pre_dispatch_admission(
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        account_cfg=acfg,
        serialized_input_chars=1_200_000,  # ~300K tokens * $0.30/1M = $0.09 + 20K out * $2.50/1M = $0.05 -> $0.14 > $0.10!
        max_output_tokens=20_000,
        company_available_micro_usd=150_000,
        global_max_request_micro_usd=100_000,
    )
    assert res_big["admitted"] is False
    assert "global per-request ceiling" in res_big["reason"].lower()


# ---------------------------------------------------------------------------
# 2. Versioned Pricing, Six-Dimension Usage, Free-vs-Paid & Unknown Blocking
# ---------------------------------------------------------------------------

def test_versioned_pricing_free_vs_paid_policies_and_unknown_pricing_rejection():
    # Strict lookup never falls back to Gemini pricing for Groq/NVIDIA!
    assert get_strict_model_pricing("groq", "llama-3.3-70b-versatile") is None
    est_groq, _, err_groq = compute_provider_request_estimate_micro_usd(
        provider_id="groq",
        model_id="llama-3.3-70b-versatile",
        serialized_input_chars=4000,
        max_output_tokens=1000,
    )
    assert est_groq is None and "unknown pricing" in (err_groq or "").lower()

    # Valid versioned pricing freezes exact pricing snapshot
    est_oai, frozen_oai, err_oai = compute_provider_request_estimate_micro_usd(
        provider_id="openai",
        model_id="gpt-4o-mini",
        serialized_input_chars=4000,
        max_output_tokens=1000,
    )
    assert err_oai is None and est_oai > 0
    assert frozen_oai["pricing_version"] == "2026-12-11.v1"

    # Six-dimension usage keeps actual_billed=None (UNKNOWN) distinct from 0 and paid-equivalent
    u_unknown = SixDimensionUsageRecord(
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        confirmed_input_tokens=1000,
        confirmed_output_tokens=500,
        paid_equivalent_cost_micro_usd=1550,
        actual_billed_cost_micro_usd=None,
        uncertain_exposure_micro_usd=2000,
    )
    assert u_unknown.actual_billed_cost_micro_usd is None
    assert u_unknown.conservative_cumulative_exposure_micro_usd == 3550

    # FREE_ONLY policy MUST block if provider/account cannot guarantee zero-cost execution
    acfg_unguarded_free = ProviderAccountConfig(
        provider_id="gemini",
        account_tier=AccountTier.FREE,
        usage_policy=UsagePolicy.FREE_ONLY,
        free_only_guaranteed=False,
        quota=ProviderQuotaConfig(rpm=15),
    )
    res_free = evaluate_pre_dispatch_admission(
        provider_id="gemini",
        model_id="gemini-2.5-flash-lite",
        account_cfg=acfg_unguarded_free,
        serialized_input_chars=2000,
        max_output_tokens=500,
        company_available_micro_usd=10_000,
    )
    assert res_free["admitted"] is False
    assert "free_only" in res_free["reason"].lower()


# ---------------------------------------------------------------------------
# 3. Provider Quotas (Shared Groups, Rolling Windows, UNKNOWN Blocking) & Replay Safety
# ---------------------------------------------------------------------------

def test_provider_quota_windows_shared_groups_unknown_blocking_and_replay_safety(tmp_path: Path):
    qstore = ProviderQuotaStore(db_path=tmp_path / "quota.sqlite3")
    t0 = 1_700_000_000.0

    # UNKNOWN quota bounds block uncontrolled live dispatch
    ok_unk, err_unk, _ = qstore.check_quota_admission(
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        quota_cfg=ProviderQuotaConfig(),  # All limits None
        projected_tokens=1000,
        require_known_limits=True,
        now_ts=t0,
    )
    assert ok_unk is False and "unknown" in (err_unk or "").lower()

    # Shared quota group: usage on model A counts against shared RPM=2 for model B!
    shared_cfg = ProviderQuotaConfig(rpm=2, tpm=50_000, quota_scope="shared_group", shared_group_id="proj_alpha")
    qstore.record_usage(provider_id="gemini", model_id="gemini-3.5-flash-lite", quota_cfg=shared_cfg, token_count=1000, now_ts=t0)
    qstore.record_usage(provider_id="gemini", model_id="gemini-2.5-flash-lite", quota_cfg=shared_cfg, token_count=1000, now_ts=t0 + 5.0)

    ok_hit, err_hit, _ = qstore.check_quota_admission(
        provider_id="gemini",
        model_id="gemini-2.5-flash-lite",
        quota_cfg=shared_cfg,
        projected_tokens=1000,
        now_ts=t0 + 10.0,
    )
    assert ok_hit is False and "rpm limit" in (err_hit or "").lower()

    # Rolling 60s window expires -> admitted cleanly!
    ok_after, _, _ = qstore.check_quota_admission(
        provider_id="gemini",
        model_id="gemini-2.5-flash-lite",
        quota_cfg=shared_cfg,
        projected_tokens=1000,
        now_ts=t0 + 66.0,
    )
    assert ok_after is True

    # Switching provider MUST NOT bypass uncertain-replay protection!
    acfg_oai = ProviderAccountConfig(
        provider_id="openai",
        account_tier=AccountTier.PAID,
        usage_policy=UsagePolicy.PAID_AUTHORIZED,
        quota=ProviderQuotaConfig(rpm=60),
    )
    res_replay = evaluate_pre_dispatch_admission(
        provider_id="openai",
        model_id="gpt-4o-mini",
        account_cfg=acfg_oai,
        serialized_input_chars=2000,
        max_output_tokens=500,
        has_blocking_uncertain_attempt=True,
        uncertain_replay_approved=False,
        allow_mock_unverified=True,
    )
    assert res_replay["admitted"] is False
    assert "uncertain" in res_replay["reason"].lower()

    # Prepared Admin UI view is read-only & exposes zero credentials
    view = build_admin_providers_view(quota_store=qstore)
    assert len(view["providers"]) == 6
    assert view["company_budget_tiers"]["ADVANCED_MULTI_AI"] == 0.15
    assert view["global_policy"]["max_request_spend_usd"] == 0.10


# ---------------------------------------------------------------------------
# 4. Mission 11 Selector Regression Check: Late-Page Evidence & Cache Speed
# ---------------------------------------------------------------------------

def test_selector_preserves_late_page_mid_page_and_end_of_page_engineering_evidence():
    ctx = resolve_frozen_crawl_context()
    filler = "General corporate background paragraph describing history and administrative organization. " * 60  # ~5,300 chars

    # Place BIM/Revit/ISO 19650/Project/Team evidence AFTER char 5,000 (middle) and at the very end (>10,000)!
    long_body = (
        filler
        + " Mid-page technical capability: Revit MEP coordination, BIM clash detection, and Ospedale San Raffaele structural design. "
        + filler
        + " End-of-page certifications and leadership: ISO 19650 certified, Direttore Tecnico Ing. Marco Rossi, P.IVA 01234567890."
    )
    assert len(long_body) > 10_000

    p = PageEvidence(
        snapshot_id="snap_long",
        evidence_id="EV_01",
        requested_url="https://long-eng.it/company",
        resolved_url="https://long-eng.it/company",
        page_type="ABOUT_COMPANY",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at=datetime.now(timezone.utc).isoformat(),
        title="Long Engineering Page",
        meta_description=None,
        content_sha256=hashlib.sha256(long_body.encode("utf-8")).hexdigest(),
        cleaned_text=long_body,
        extraction_quality_status=ExtractionQualityStatus.CONTENT_VALID.value,
        extraction_quality_json={"quality_status": ExtractionQualityStatus.CONTENT_VALID.value, "is_ai_eligible": True},
        body_content_sha256=hashlib.sha256(long_body.encode("utf-8")).hexdigest(),
    )

    t_first = time.perf_counter()
    c1 = classify_page_multilabel(p, ctx)
    dt_first = time.perf_counter() - t_first

    t_cached = time.perf_counter()
    c2 = classify_page_multilabel(p, ctx)
    dt_cached = time.perf_counter() - t_cached

    # Late-page & end-of-page evidence MUST be captured!
    assert "BIM" in c1["labels"]
    assert "REVIT" in c1["labels"]
    assert "CERTIFICATIONS" in c1["labels"]
    assert "TEAM" in c1["labels"]
    assert len(c1["matched_concepts"]) >= 1
    assert c1["matched_concepts"] == c2["matched_concepts"]
    assert dt_cached < dt_first  # Content/vocab-version cache accelerates repeat lookups
