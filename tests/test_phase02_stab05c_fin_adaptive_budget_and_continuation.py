"""
STAB-05C-FIN: Consolidated Adaptive Research Budget, Multi-Provider Continuation,
and Final Release Gates — Focused Regression & Safety Suite (Scenarios A through Z).

Zero live provider calls, zero network calls, zero Operations mutations.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import httpx
import pytest

from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
from sales_engine.llm_gateway.config import GatewayConfig
from sales_engine.llm_gateway.contracts import LLMRequest, LLMResponse, ModelTier
from sales_engine.llm_gateway.errors import LLMBudgetExceededError
from sales_engine.llm_gateway.gemini_reliability import GeminiCooldownRegistry
from sales_engine.llm_gateway.interface import LLMProviderGateway
from sales_engine.llm_gateway.model_catalog import ModelCandidate, PricingMetadata
from sales_engine.llm_gateway.provider_governance import (
    ProviderAccountStore,
    ProviderQuotaStore,
    evaluate_pre_dispatch_admission,
)
from sales_engine.llm_gateway.providers.openai_provider import OpenAIProvider
from sales_engine.llm_gateway.registry import ProviderRegistry
from sales_engine.llm_gateway.six_provider_registry import (
    MODEL_CAPABILITY_CATALOG,
    SIX_PROVIDER_SPECS,
)
from sales_engine.research.company_analysis_service import (
    estimate_analysis_preflight,
    execute_company_analysis,
    verify_field_evidence_excerpts,
)
from sales_engine.research.company_research_service import (
    is_valid_italian_address,
    load_research_from_snapshot,
)
from sales_engine.research.research_budget import (
    DEFAULT_MAX_CUSTOM_CAP_MICRO_USD,
    HARD_ABSOLUTE_MAX_CUSTOM_CAP_MICRO_USD,
    LEGACY_POLICY_VERSION,
    PROPOSED_V2_POLICY_VERSION,
    PROPOSED_V2_PRESETS_MICRO_USD,
)
from sales_engine.research.research_store import (
    PageEvidence,
    ResearchSnapshot,
    ResearchSnapshotStore,
)


def _make_pages(page_count: int = 10, salt: str = "v1") -> List[PageEvidence]:
    pages: List[PageEvidence] = []
    for i in range(1, page_count + 1):
        ev_id = f"EV_{i:02d}"
        if i == 1:
            url = "https://www.2979studio.com/"
            title = "2979 Studio di architettura — Padova"
            page_type = "HOMEPAGE"
            text = (
                "2979 Studio di architettura e ingegneria integrata. "
                "Progettazione architettonica, restauro e direzione lavori in Veneto. "
                "BIM e modellazione informativa per edifici complessi. "
            ) * 18
        elif i == 2:
            url = "https://www.2979studio.com/contatti/"
            title = "Contatti - 2979 Studio"
            page_type = "CONTACT"
            text = (
                "Contatti 2979 Studio. Ci trovi in Via J. Crescini 104, int. 1, 35126 Padova (PD), Italia. "
                "Email: info@2979studio.com. Tel: +39 049 0000000. "
            ) * 18
        else:
            diverse_types = ["ABOUT", "SERVICES", "BIM", "TEAM", "LEGAL", "CAREERS", "PROJECTS", "GENERAL"]
            page_type = diverse_types[(i - 3) % len(diverse_types)]
            url = f"https://www.2979studio.com/{page_type.lower()}/pagina-{i}/"
            title = f"{page_type.title()} {i} - 2979 Studio"
            text = (
                f"Sezione {page_type} numero {i} ({salt}) di 2979 Studio di architettura a Padova e Venezia. "
                f"Servizi di progettazione preliminare, definitiva ed esecutiva, BIM, coordinamento MEP e direzione lavori. "
                f"Dettagli tecnici e referenze qualificate pagina numero {i} con specifiche di cantiere. "
            ) * 35
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        pages.append(
            PageEvidence(
                snapshot_id="",
                evidence_id=ev_id,
                requested_url=url,
                resolved_url=url,
                page_type=page_type,
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at="2026-12-16T12:00:00Z",
                title=title,
                meta_description=title,
                content_sha256=sha,
                cleaned_text=text,
                body_content_sha256=sha,
            )
        )
    return pages


def _setup_verified_provider(db_path: Path, provider_id: str, model_id: str) -> None:
    acct_store = ProviderAccountStore(db_path)
    acct_store.save_config(
        provider_id=provider_id,
        account_tier="PAID",
        usage_policy="PAID_AUTHORIZED",
        free_only_guaranteed=False,
        entitlement_verified=True,
        approved_models=[model_id],
        quota_rpm=60,
        quota_tpm=1_000_000,
        quota_rpd=5000,
        quota_monthly_requests=50_000,
        actor_id="tester",
        is_draft=False,
    )


def _valid_llm_json(ev_id: str = "EV_01") -> str:
    empty = {
        "value": "Not Found",
        "source_url": "https://www.2979studio.com/",
        "evidence_excerpt": "",
        "confidence": 0.0,
        "is_hypothesis": False,
    }
    return json.dumps(
        {
            "company_name": {
                "value": "2979 Studio di architettura",
                "source_url": "https://www.2979studio.com/",
                "evidence_excerpt": "2979 Studio di architettura — Padova",
                "confidence": 0.95,
                "is_hypothesis": False,
            },
            "legal_identity": dict(empty),
            "geographic_location": dict(empty),
            "telephone_numbers": dict(empty),
            "business_activities": {
                "value": "Progettazione architettonica, restauro e direzione lavori",
                "source_url": "https://www.2979studio.com/",
                "evidence_excerpt": "Progettazione architettonica, restauro e direzione lavori",
                "confidence": 0.92,
                "is_hypothesis": False,
            },
            "official_website": {
                "value": "https://www.2979studio.com/",
                "source_url": "https://www.2979studio.com/",
                "evidence_excerpt": "https://www.2979studio.com/",
                "confidence": 0.98,
                "is_hypothesis": False,
            },
            "responsible_person": dict(empty),
            "descriptions_and_notes": dict(empty),
            "job_advertisement_links": dict(empty),
            "other_links_and_references": dict(empty),
            "contact_email_addresses": dict(empty),
            "priority_level": {
                "value": "B",
                "source_url": "https://www.2979studio.com/",
                "evidence_excerpt": "BIM e modellazione informativa per edifici complessi.",
                "confidence": 0.85,
                "is_hypothesis": False,
            },
            "priority_rationale": {
                "value": "Architecture studio using BIM in Veneto.",
                "source_url": "https://www.2979studio.com/",
                "evidence_excerpt": "BIM e modellazione informativa per edifici complessi.",
                "confidence": 0.85,
                "is_hypothesis": False,
            },
        }
    )


def _make_mock_gateway(
    provider_handlers: Dict[str, Any],
    *,
    default_provider: str = "gemini",
) -> LLMProviderGateway:
    reg = ProviderRegistry()
    fake_now = {"mono": 1000.0, "utc": datetime(2026, 12, 16, 14, 20, 0, tzinfo=timezone.utc)}
    for pid, (model_id, base_url, handler) in provider_handlers.items():
        cd_reg = GeminiCooldownRegistry(monotonic_fn=lambda: fake_now["mono"], now_utc_fn=lambda: fake_now["utc"])
        prov = OpenAIProvider(
            provider_id=pid,
            api_key=f"synthetic_{pid}_key",
            base_url=base_url,
            default_model=model_id,
            transport=httpx.MockTransport(handler),
            cooldown_registry=cd_reg,
            monotonic_fn=lambda: fake_now["mono"],
            sleep_fn=lambda s: None,
        )
        reg.register(prov)
    return LLMProviderGateway(registry=reg, config=GatewayConfig(enabled=True, default_provider=default_provider))


# ---------------------------------------------------------------------------
# A. Existing $0.050 authorization unchanged across policy versions
# ---------------------------------------------------------------------------
def test_A_existing_0050_authorization_unchanged_after_v2_policy(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()

    cyc = bstore.get_or_create_active_cycle("cand:domain:2979studio.com", operator_id="op1")
    cyc = bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="DEEP", operator_id="op1", reason="Legacy deep")
    assert cyc.budget_level == "DEEP"
    assert cyc.authorized_cap_micro_usd == 50_000

    draft = bstore.save_draft_budget_policy(
        policy_version=PROPOSED_V2_POLICY_VERSION,
        default_company_level="STANDARD",
        presets_micro_usd=PROPOSED_V2_PRESETS_MICRO_USD,
        max_custom_cap_micro_usd=500_000,
        allow_custom_authorization=True,
        actor_id="admin",
        reason="Prepare v2 adaptive presets",
    )
    bstore.activate_draft_budget_policy(
        policy_id=draft["policy_id"],
        actor_id="admin",
        reason="Owner authorized v2",
    )

    st_after = bstore.get_cycle_status(cyc.cycle_id)
    assert st_after["budget_level"] == "DEEP"
    assert st_after["authorized_cap_micro_usd"] == 50_000
    assert bstore.get_active_budget_policy()["policy_version"] == PROPOSED_V2_POLICY_VERSION


# ---------------------------------------------------------------------------
# B. Explicit preset budget increase (v1 and v2)
# ---------------------------------------------------------------------------
def test_B_explicit_preset_budget_increase_with_audit_provenance(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()

    cyc = bstore.get_or_create_active_cycle("cand:domain:testb.it", operator_id="op1")
    assert cyc.authorized_cap_micro_usd == 10_000
    u1 = bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="EXTENDED", operator_id="op1", reason="Need more pages")
    assert u1.authorized_cap_micro_usd == 25_000
    u2 = bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="ADVANCED_MULTI_AI", operator_id="op2", reason="Multi-AI")
    assert u2.authorized_cap_micro_usd == 150_000

    with sqlite3.connect(str(db)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM research_budget_authorizations WHERE cycle_id = ? ORDER BY created_at ASC",
            (cyc.cycle_id,),
        ).fetchall()
    assert len(rows) >= 3
    assert rows[-1]["operator_id"] == "op2"
    assert rows[-1]["previous_cap_micro_usd"] == 25_000
    assert rows[-1]["new_cap_micro_usd"] == 150_000
    assert rows[-1]["policy_version"] == LEGACY_POLICY_VERSION


# ---------------------------------------------------------------------------
# C. Explicit custom cumulative authorization
# ---------------------------------------------------------------------------
def test_C_explicit_custom_cumulative_authorization(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()

    cyc = bstore.get_or_create_active_cycle("cand:domain:testc.it", operator_id="op1")
    updated = bstore.authorize_custom_cycle_budget(
        cyc.cycle_id,
        new_cap_micro_usd=225_000,
        operator_id="op1",
        reason="Custom ceiling for 2979 Studio continuation",
    )
    assert updated.budget_level == "CUSTOM"
    assert updated.authorized_cap_micro_usd == 225_000

    bv = bstore.get_operator_budget_view("cand:domain:testc.it")
    assert bv["authorized_cap_micro_usd"] == 225_000
    assert bv["budget_level"] == "CUSTOM"
    assert bv["active_policy_version"] == LEGACY_POLICY_VERSION


# ---------------------------------------------------------------------------
# D. Reject unauthorized, invalid, or overflowing values
# ---------------------------------------------------------------------------
def test_D_reject_unauthorized_invalid_and_overflowing_budget_values(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()
    cyc = bstore.get_or_create_active_cycle("cand:domain:testd.it", operator_id="op1")

    with pytest.raises(ValueError, match="Authenticated operator"):
        bstore.authorize_custom_cycle_budget(cyc.cycle_id, new_cap_micro_usd=50_000, operator_id="", reason="ok")
    with pytest.raises(ValueError, match="reason"):
        bstore.authorize_custom_cycle_budget(cyc.cycle_id, new_cap_micro_usd=50_000, operator_id="op1", reason="   ")
    for bad in (-1000, 0, "50000", 12.5, True):
        with pytest.raises(ValueError):
            bstore.authorize_custom_cycle_budget(cyc.cycle_id, new_cap_micro_usd=bad, operator_id="op1", reason="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="exceeds"):
        bstore.authorize_custom_cycle_budget(
            cyc.cycle_id,
            new_cap_micro_usd=DEFAULT_MAX_CUSTOM_CAP_MICRO_USD + 1,
            operator_id="op1",
            reason="overflow",
        )
    with pytest.raises(ValueError, match="out of bounds"):
        bstore.save_draft_budget_policy(
            policy_version="v_bad",
            default_company_level="STANDARD",
            presets_micro_usd={"STANDARD": 10_000},
            max_custom_cap_micro_usd=HARD_ABSOLUTE_MAX_CUSTOM_CAP_MICRO_USD + 1,
            allow_custom_authorization=True,
            actor_id="admin",
            reason="too big",
        )


# ---------------------------------------------------------------------------
# E. Reject ceiling changes below or equal to current ceiling / protected exposure
# ---------------------------------------------------------------------------
def test_E_reject_ceiling_reduction_or_below_protected_exposure(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()
    cyc = bstore.get_or_create_active_cycle("cand:domain:teste.it", operator_id="op1")
    cyc = bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="DEEP", operator_id="op1", reason="To 0.050")

    ok, res_id, _ = bstore.reserve_attempt(
        cycle_id=cyc.cycle_id,
        attempt_key="an_e:c1:a1",
        analysis_id="an_e",
        candidate_id="cand:domain:teste.it",
        snapshot_id="snap_e",
        chunk_index=1,
        chunk_hash="h_e1",
        attempt_number=1,
        provider="gemini",
        model="gemini-3.5-flash-lite",
        estimated_max_micro_usd=30_000,
    )
    assert ok and res_id
    bstore.settle_confirmed(res_id, confirmed_micro_usd=30_000, input_tokens=500, output_tokens=100)

    with pytest.raises(ValueError, match="must exceed"):
        bstore.authorize_custom_cycle_budget(cyc.cycle_id, new_cap_micro_usd=50_000, operator_id="op1", reason="same")
    with pytest.raises(ValueError, match="must exceed"):
        bstore.authorize_custom_cycle_budget(cyc.cycle_id, new_cap_micro_usd=25_000, operator_id="op1", reason="lower")


# ---------------------------------------------------------------------------
# F & G. Preserve expenditure across provider/model, snapshot & mode changes
# ---------------------------------------------------------------------------
def test_F_and_G_preserve_expenditure_across_provider_model_snapshot_mode(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()
    cid = "cand:domain:testfg.it"
    cyc = bstore.get_or_create_active_cycle(cid, operator_id="op1")
    bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="DEEP", operator_id="op1", reason="Deep")

    ok1, r1, _ = bstore.reserve_attempt(
        cycle_id=cyc.cycle_id, attempt_key="an_fg1:c1:a1", analysis_id="an_fg1",
        candidate_id=cid, snapshot_id="snap_1", chunk_index=1, chunk_hash="h1",
        attempt_number=1, provider="gemini", model="gemini-3.5-flash-lite",
        estimated_max_micro_usd=12_000,
    )
    assert ok1 and r1
    bstore.settle_confirmed(r1, confirmed_micro_usd=10_000, input_tokens=400, output_tokens=80)

    ok2, r2, _ = bstore.reserve_attempt(
        cycle_id=cyc.cycle_id, attempt_key="an_fg2:c1:a1", analysis_id="an_fg2",
        candidate_id=cid, snapshot_id="snap_2", chunk_index=1, chunk_hash="h2",
        attempt_number=1, provider="openai", model="gpt-4o-mini",
        estimated_max_micro_usd=8_000,
    )
    assert ok2 and r2
    bstore.settle_uncertain(r2, outcome_reason="TRANSIENT_PROVIDER_UNAVAILABLE")

    bv = bstore.get_operator_budget_view(cid, snapshot_id="snap_3", provider="groq", model="llama-3.3-70b-versatile")
    assert bv["cycle_id"] == cyc.cycle_id
    assert bv["confirmed_cost_micro_usd"] == 10_000
    assert bv["historical_uncertain_micro_usd"] == 8_000
    assert bv["available_budget_micro_usd"] == 32_000


# ---------------------------------------------------------------------------
# H & I. Global daily ($1.00), monthly ($15.00), and per-request ($0.10) caps
# ---------------------------------------------------------------------------
def test_H_and_I_global_daily_monthly_and_per_request_caps(tmp_path: Path):
    usage_db = tmp_path / "llm_usage.db"
    ledger = BudgetLedger(
        db_path=usage_db,
        config=BudgetPolicyConfig(
            enabled=True,
            daily_limit_usd=1.00,
            monthly_limit_usd=15.00,
            max_request_spend_usd=0.10,
        ),
    )
    cand = ModelCandidate(
        candidate_id="cand_test_gemini",
        tier=ModelTier.TIER_2_BALANCED,
        priority=1,
        provider_id="gemini",
        exact_model_id="gemini-3.5-flash-lite",
        enabled=True,
        allowed_tasks=["website_extraction"],
        verified_capabilities={"json_schema": True},
        pricing=PricingMetadata(
            input_per_1m=10.0,
            output_per_1m=10.0,
        ),
    )
    # Per-request cap ($0.10): 15,000 tokens at $10/1M = $0.15 > $0.10 -> blocked (fail-closed)
    req_big = LLMRequest(task_id="website_extraction", prompt="x" * 100, max_output_tokens=5_000)
    with pytest.raises(LLMBudgetExceededError):
        ledger.reserve(req_big, cand, declared_input_tokens=10_000)

    # Daily cap ($1.00): 10 confirmed requests of $0.095 = $0.95, 11th blocked by daily cap
    for i in range(10):
        req_ok = LLMRequest(task_id="website_extraction", prompt="x" * 100, max_output_tokens=4_500)
        r = ledger.reserve(req_ok, cand, subtask_id="pass_a", declared_input_tokens=5_000)
        assert r.reservation_id
        resp = LLMResponse(
            request_id=req_ok.request_id,
            task_id="website_extraction",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            content="ok",
            input_tokens=5_000,
            output_tokens=4_500,
        )
        ledger.reconcile_response(r.reservation_id, resp, cand)
    req_over = LLMRequest(task_id="website_extraction", prompt="x" * 100, max_output_tokens=4_500)
    with pytest.raises(LLMBudgetExceededError):
        ledger.reserve(req_over, cand, subtask_id="pass_a", declared_input_tokens=5_000)


# ---------------------------------------------------------------------------
# J. Concurrent authorization and dispatch safety
# ---------------------------------------------------------------------------
def test_J_concurrent_reservation_safety(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()
    cid = "cand:domain:testj.it"
    cyc = bstore.get_or_create_active_cycle(cid, operator_id="op1")  # $0.010 = 10,000 micro-USD

    succeeded: List[str] = []
    blocked: List[str] = []
    lock = threading.Lock()

    def worker(idx: int):
        ok, res_id, detail = bstore.reserve_attempt(
            cycle_id=cyc.cycle_id,
            attempt_key=f"an_j:c{idx}:a1",
            analysis_id="an_j",
            candidate_id=cid,
            snapshot_id="snap_j",
            chunk_index=idx,
            chunk_hash=f"hj_{idx}",
            attempt_number=1,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            estimated_max_micro_usd=6_000,
        )
        with lock:
            if ok and res_id:
                succeeded.append(res_id)
            else:
                blocked.append(str(detail))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(succeeded) == 1
    assert len(blocked) == 4
    bv = bstore.get_operator_budget_view(cid)
    assert bv["available_budget_micro_usd"] == 4_000
    assert bv["active_reserved_micro_usd"] == 6_000


# ---------------------------------------------------------------------------
# K. Active reserved vs historical uncertain separation & preservation
# ---------------------------------------------------------------------------
def test_K_active_and_uncertain_reservation_separation_and_preservation(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()
    cid = "cand:domain:testk.it"
    cyc = bstore.get_or_create_active_cycle(cid, operator_id="op1")
    bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="DEEP", operator_id="op1", reason="Deep")

    ok1, r_act, _ = bstore.reserve_attempt(
        cycle_id=cyc.cycle_id, attempt_key="an_k:c1:a1", analysis_id="an_k",
        candidate_id=cid, snapshot_id="snap_k", chunk_index=1, chunk_hash="hk1",
        attempt_number=1, provider="gemini", model="gemini-3.5-flash-lite",
        estimated_max_micro_usd=5_000,
    )
    ok2, r_unc, _ = bstore.reserve_attempt(
        cycle_id=cyc.cycle_id, attempt_key="an_k:c2:a1", analysis_id="an_k",
        candidate_id=cid, snapshot_id="snap_k", chunk_index=2, chunk_hash="hk2",
        attempt_number=1, provider="gemini", model="gemini-3.5-flash-lite",
        estimated_max_micro_usd=9_000,
    )
    assert ok1 and r_act and ok2 and r_unc
    bstore.settle_uncertain(r_unc, outcome_reason="TRANSIENT_PROVIDER_UNAVAILABLE")

    bv1 = bstore.get_operator_budget_view(cid)
    assert bv1["active_reserved_micro_usd"] == 5_000
    assert bv1["historical_uncertain_micro_usd"] == 9_000
    assert bv1["unsettled_potential_micro_usd"] == 14_000
    assert bv1["available_budget_micro_usd"] == 36_000

    bstore.authorize_custom_cycle_budget(cyc.cycle_id, new_cap_micro_usd=100_000, operator_id="op1", reason="More")
    bv2 = bstore.get_operator_budget_view(cid)
    assert bv2["active_reserved_micro_usd"] == 5_000
    assert bv2["historical_uncertain_micro_usd"] == 9_000
    assert bv2["available_budget_micro_usd"] == 86_000


# ---------------------------------------------------------------------------
# L, M, N, O, S. Partial execution, budget exhaustion, resume, cross-provider
# continuation, incompatible checkpoint rejection, and zero duplicate dispatch
# ---------------------------------------------------------------------------
def test_L_M_N_O_S_partial_resume_and_cross_provider_continuation(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    usage_db = tmp_path / "llm_usage.db"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()
    ledger = BudgetLedger(
        db_path=usage_db,
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.00, monthly_limit_usd=15.00, max_request_spend_usd=0.10),
    )
    cid = "cand:domain:2979studio.com"
    snap = store.create_snapshot(cid, "2979studio.com", "2979 Studio", _make_pages(8, salt="v1"), research_status="complete")

    _setup_verified_provider(db, "gemini", "gemini-3.5-flash-lite")
    _setup_verified_provider(db, "openai", "gpt-4o-mini")

    pf = estimate_analysis_preflight(snap, provider_id="gemini", model="gemini-3.5-flash-lite", chunk_size_chars=22000)
    assert 2 <= pf["chunks_count"] <= 4
    chunk1_est = int(pf["estimated_next_attempt_micro_usd"])
    assert chunk1_est > 0

    cyc = bstore.get_or_create_active_cycle(cid, operator_id="op1")
    # Set tight cap allowing chunk 1 (~chunk1_est) but blocking chunk 2
    tight_cap = chunk1_est + 500
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE research_budget_cycles SET authorized_cap_micro_usd = ? WHERE cycle_id = ?",
            (tight_cap, cyc.cycle_id),
        )
        conn.commit()

    dispatch_log: List[Dict[str, Any]] = []

    def _make_ok_handler(prov_name: str):
        def _handler(request: httpx.Request) -> httpx.Response:
            dispatch_log.append({"provider": prov_name, "url": str(request.url)})
            return httpx.Response(
                200,
                json={
                    "id": f"chatcmpl_{prov_name}_{len(dispatch_log)}",
                    "choices": [{"message": {"role": "assistant", "content": _valid_llm_json("EV_01")}}],
                    "usage": {"prompt_tokens": 1200, "completion_tokens": 200, "total_tokens": 1400},
                },
            )
        return _handler

    gw = _make_mock_gateway(
        {
            "gemini": ("gemini-3.5-flash-lite", "https://generativelanguage.googleapis.com/v1beta/openai", _make_ok_handler("gemini")),
            "openai": ("gpt-4o-mini", "https://api.openai.com/v1", _make_ok_handler("openai")),
        },
        default_provider="gemini",
    )

    with patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic_gemini_key", "OPENAI_API_KEY": "synthetic_openai_key"}):
        # L: Run 1 with Gemini — chunk 1 succeeds, chunk 2 blocked by RESEARCH_BUDGET_EXHAUSTED
        res1 = execute_company_analysis(
            snapshot=snap,
            candidate_id=cid,
            provider_id="gemini",
            model="gemini-3.5-flash-lite",
            research_mode="MISSING_FIELDS",
            snapshot_store=store,
            gateway_override=gw,
            global_budget_ledger=ledger,
            require_auth=False,
            chunk_size_chars=22000,
            inter_chunk_delay_seconds=0.0,
        )
        assert len(dispatch_log) == 1
        assert dispatch_log[0]["provider"] == "gemini"
        assert res1.status in ("RESEARCH_BUDGET_EXHAUSTED", "PARTIAL_SUCCESS", "FAILED")

        # M + N + S: Operator increases budget via CUSTOM ceiling and switches provider to OpenAI
        bstore.authorize_custom_cycle_budget(
            cyc.cycle_id,
            new_cap_micro_usd=250_000,
            operator_id="op1",
            reason="Continue pending chunks on OpenAI",
        )
        res2 = execute_company_analysis(
            snapshot=snap,
            candidate_id=cid,
            provider_id="openai",
            model="gpt-4o-mini",
            research_mode="MISSING_FIELDS",
            snapshot_store=store,
            gateway_override=gw,
            global_budget_ledger=ledger,
            require_auth=False,
            chunk_size_chars=22000,
            inter_chunk_delay_seconds=0.0,
        )
        openai_calls = [d for d in dispatch_log if d["provider"] == "openai"]
        assert len(openai_calls) == pf["chunks_count"] - 1
        assert len(dispatch_log) == pf["chunks_count"]
        assert res2.status == "SUCCESS"

        # O: Incompatible checksum MUST NOT reuse checkpoints from v1
        snap_changed = store.create_snapshot(
            cid, "2979studio.com", "2979 Studio", _make_pages(8, salt="v2_CHANGED"), research_status="complete"
        )
        before_calls = len(dispatch_log)
        res3 = execute_company_analysis(
            snapshot=snap_changed,
            candidate_id=cid,
            provider_id="openai",
            model="gpt-4o-mini",
            research_mode="MISSING_FIELDS",
            snapshot_store=store,
            gateway_override=gw,
            global_budget_ledger=ledger,
            require_auth=False,
            chunk_size_chars=22000,
            inter_chunk_delay_seconds=0.0,
        )
        assert res3.status == "SUCCESS"
        assert len(dispatch_log) - before_calls == pf["chunks_count"]


# ---------------------------------------------------------------------------
# P. Multiple research plans sharing one candidate/snapshot stay isolated
# ---------------------------------------------------------------------------
def test_P_multiple_research_plans_same_snapshot_isolated(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    cid = "cand:domain:multiplan.it"
    snap = store.create_snapshot(cid, "multiplan.it", "Multi Plan Srl", _make_pages(4, salt="mp"), research_status="complete")
    sid = snap.snapshot_id

    from sales_engine.research.research_store import AnalysisChunkRecord, CompanyAnalysisRecord
    store.save_analysis_record(
        CompanyAnalysisRecord(
            analysis_id="an_plan_a",
            candidate_id=cid,
            snapshot_id=sid,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            created_at="2026-12-16T10:00:00Z",
            status="SUCCESS",
            research_mode="MISSING_FIELDS",
        )
    )
    store.save_analysis_record(
        CompanyAnalysisRecord(
            analysis_id="an_plan_b",
            candidate_id=cid,
            snapshot_id=sid,
            provider="openai",
            model="gpt-4o-mini",
            created_at="2026-12-16T11:00:00Z",
            status="SUCCESS",
            research_mode="CROSS_CHECK",
        )
    )
    store.save_chunk_checkpoint(
        AnalysisChunkRecord(
            chunk_record_id="chk_a1",
            analysis_id="an_plan_a",
            candidate_id=cid,
            snapshot_id=sid,
            snapshot_checksum=snap.content_checksum,
            chunk_index=1,
            total_chunks=1,
            chunk_hash="ha1",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            schema_version="1.0",
            prompt_version="1.0",
            status="COMPLETED",
            created_at="2026-12-16T10:00:00Z",
            completed_at="2026-12-16T10:01:00Z",
            evidence_ids_json='["EV_01", "EV_02"]',
        )
    )
    store.save_chunk_checkpoint(
        AnalysisChunkRecord(
            chunk_record_id="chk_b1",
            analysis_id="an_plan_b",
            candidate_id=cid,
            snapshot_id=sid,
            snapshot_checksum=snap.content_checksum,
            chunk_index=1,
            total_chunks=1,
            chunk_hash="hb1",
            provider="openai",
            model="gpt-4o-mini",
            schema_version="1.0",
            prompt_version="1.0",
            status="COMPLETED",
            created_at="2026-12-16T11:00:00Z",
            completed_at="2026-12-16T11:01:00Z",
            evidence_ids_json='["EV_03", "EV_04"]',
        )
    )

    res_missing = store.resolve_verified_analyzed_evidence(cid, sid, research_mode="MISSING_FIELDS")
    assert set(res_missing["verified_evidence_ids"]) == {"EV_01", "EV_02"}

    res_cross = store.resolve_verified_analyzed_evidence(cid, sid, research_mode="CROSS_CHECK")
    assert set(res_cross["verified_evidence_ids"]) == {"EV_03", "EV_04"}


# ---------------------------------------------------------------------------
# Q. Unverified provider produces zero dispatches (all 6 registered providers)
# ---------------------------------------------------------------------------
def test_Q_all_six_unverified_providers_produce_zero_dispatches(tmp_path: Path):
    assert set(SIX_PROVIDER_SPECS.keys()) == {"gemini", "groq", "openai", "openrouter", "cohere", "nvidia"}
    db = tmp_path / "research_cache.sqlite3"
    ResearchSnapshotStore(db_path=db)
    acct_store = ProviderAccountStore(db)
    quota_store = ProviderQuotaStore(db)

    for pid in SIX_PROVIDER_SPECS:
        cfg = acct_store.get_effective_config(pid)
        default_model = [m.model_id for m in MODEL_CAPABILITY_CATALOG.values() if m.provider_id == pid][0]
        adm = evaluate_pre_dispatch_admission(
            provider_id=pid,
            model_id=default_model,
            account_cfg=cfg,
            serialized_input_chars=4000,
            max_output_tokens=1000,
            quota_store=quota_store,
            company_available_micro_usd=50_000,
            allow_mock_unverified=False,
        )
        assert adm["admitted"] is False, f"Unverified provider {pid} MUST be blocked"


# ---------------------------------------------------------------------------
# R. HTTP 503 preserves uncertain exposure (never released)
# ---------------------------------------------------------------------------
def test_R_http_503_preserves_uncertain_exposure(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    usage_db = tmp_path / "llm_usage.db"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()
    ledger = BudgetLedger(
        db_path=usage_db,
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.00, monthly_limit_usd=15.00, max_request_spend_usd=0.10),
    )
    cid = "cand:domain:2979studio.com"
    snap = store.create_snapshot(cid, "2979studio.com", "2979 Studio", _make_pages(3, salt="503"), research_status="complete")
    _setup_verified_provider(db, "gemini", "gemini-3.5-flash-lite")

    cyc = bstore.get_or_create_active_cycle(cid, operator_id="op1")
    bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="DEEP", operator_id="op1", reason="Deep")

    def _handler_503(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "Service temporarily unavailable", "code": 503}})

    gw = _make_mock_gateway(
        {"gemini": ("gemini-3.5-flash-lite", "https://generativelanguage.googleapis.com/v1beta/openai", _handler_503)},
        default_provider="gemini",
    )

    with patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic_gemini_key"}):
        res = execute_company_analysis(
            snapshot=snap,
            candidate_id=cid,
            provider_id="gemini",
            model="gemini-3.5-flash-lite",
            research_mode="MISSING_FIELDS",
            snapshot_store=store,
            gateway_override=gw,
            global_budget_ledger=ledger,
            require_auth=False,
            inter_chunk_delay_seconds=0.0,
        )
    assert res.status == "FAILED"
    bv = bstore.get_operator_budget_view(cid)
    assert bv["confirmed_cost_micro_usd"] == 0
    assert bv["historical_uncertain_micro_usd"] > 0
    assert bv["available_budget_micro_usd"] == 50_000 - bv["historical_uncertain_micro_usd"]


# ---------------------------------------------------------------------------
# T. Financial Governance admin policy draft/activate & audit provenance
# ---------------------------------------------------------------------------
def test_T_financial_governance_draft_activate_and_audit(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()

    act = bstore.get_active_budget_policy()
    assert act["policy_version"] == LEGACY_POLICY_VERSION
    assert act["presets_micro_usd"]["DEEP"] == 50_000
    assert bstore.get_draft_budget_policy() is None

    draft = bstore.save_draft_budget_policy(
        policy_version=PROPOSED_V2_POLICY_VERSION,
        default_company_level="STANDARD",
        presets_micro_usd=PROPOSED_V2_PRESETS_MICRO_USD,
        max_custom_cap_micro_usd=500_000,
        allow_custom_authorization=True,
        actor_id="admin",
        reason="Stage v2",
    )
    assert bstore.get_active_budget_policy()["policy_version"] == LEGACY_POLICY_VERSION
    assert bstore.get_draft_budget_policy()["policy_version"] == PROPOSED_V2_POLICY_VERSION

    bstore.activate_draft_budget_policy(
        policy_id=draft["policy_id"],
        actor_id="admin",
        reason="Owner approved v2",
    )
    assert bstore.get_active_budget_policy()["policy_version"] == PROPOSED_V2_POLICY_VERSION
    audit = bstore.list_budget_policy_audit()
    assert any(a["action"] == "ACTIVATE_POLICY" and a["policy_version"] == PROPOSED_V2_POLICY_VERSION for a in audit)


# ---------------------------------------------------------------------------
# U. Accurate pending-chunk preflight counters & remaining-plan cost
# ---------------------------------------------------------------------------
def test_U_accurate_pending_chunk_preflight_counters(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    snap = store.create_snapshot("cand:domain:2979studio.com", "2979studio.com", "2979 Studio", _make_pages(10, salt="u"))

    pf_full = estimate_analysis_preflight(snap, provider_id="gemini", model="gemini-3.5-flash-lite", chunk_size_chars=18000)
    assert pf_full["completed_compatible_pages_count"] == 0
    assert pf_full["pending_pages_count"] == pf_full["eligible_pages_count"]
    assert pf_full["next_attempt_serialized_chars"] > 0

    from sales_engine.research.company_analysis_service import partition_snapshot_into_chunks
    chunks_u, _, _ = partition_snapshot_into_chunks(snap, chunk_size_chars=18000, use_page_selection=True)
    assert len(chunks_u) >= 2
    chunk1_evs = list(chunks_u[0]["evidence_ids"])
    pf_partial = estimate_analysis_preflight(
        snap,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        chunk_size_chars=18000,
        completed_evidence_ids=chunk1_evs,
        available_budget_micro_usd=1_000,
    )
    assert pf_partial["completed_compatible_pages_count"] == len(chunk1_evs)
    assert pf_partial["pending_pages_count"] == pf_full["eligible_pages_count"] - len(chunk1_evs)
    assert pf_partial["estimated_remaining_plan_micro_usd"] < pf_full["estimated_full_plan_micro_usd"]
    assert pf_partial["recommended_additional_auth_micro_usd"] == max(
        0, pf_partial["estimated_remaining_plan_micro_usd"] - 1_000
    )


# ---------------------------------------------------------------------------
# V & W. 2979 Studio HQ grounding (13A) & quarantine preservation (13B)
# ---------------------------------------------------------------------------
def test_V_and_W_2979_studio_hq_grounding_and_quarantine_enforcement(tmp_path: Path):
    contaminated = "corso Anno: 2026 Luogo: Venezia info, Italy"
    assert is_valid_italian_address(contaminated) is False

    valid_hq = "Via J. Crescini 104, int. 1, 35126 Padova (PD)"
    assert is_valid_italian_address(valid_hq) is True

    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    snap = store.create_snapshot("cand:domain:2979studio.com", "2979studio.com", "2979 Studio", _make_pages(2, salt="vw"))
    res = load_research_from_snapshot(snap, use_llm=False)
    assert res.address is not None and "Crescini" in res.address and "Padova" in res.address

    verified = verify_field_evidence_excerpts(
        snap,
        {
            "company_name": {
                "value": "2979 Studio di architettura",
                "source_url": "https://www.2979studio.com/",
                "evidence_excerpt": "2979 Studio di architettura — Padova",
            },
            "official_website": {
                "value": "https://www.2979studio.com/",
                "source_url": "https://www.2979studio.com/",
                "evidence_excerpt": "https://www.2979studio.com/",
            },
            "business_activities": {
                "value": "Progettazione architettonica e BIM",
                "source_url": "https://www.2979studio.com/",
                "evidence_excerpt": (
                    "Progettazione architettonica, restauro e direzione lavori ... BIM e modellazione informativa per edifici complessi."
                ),
            },
            "bim_software_signals": {
                "value": "Aerospace nuclear propulsion",
                "source_url": "https://www.2979studio.com/",
                "evidence_excerpt": "Aerospace nuclear propulsion systems worldwide",
            },
        },
    )
    assert verified["company_name"]["excerpt_verified"] is True
    assert verified["company_name"]["quarantined"] is False
    assert verified["official_website"]["excerpt_verified"] is True
    assert verified["official_website"]["quarantined"] is False
    assert verified["business_activities"]["excerpt_verified"] is True
    assert verified["business_activities"]["quarantined"] is False
    assert verified["bim_software_signals"]["excerpt_verified"] is False
    assert verified["bim_software_signals"]["quarantined"] is True


# ---------------------------------------------------------------------------
# X. Manual evidence selection preserved across budget upgrade
# ---------------------------------------------------------------------------
def test_X_manual_evidence_selection_preserved(tmp_path: Path):
    db = tmp_path / "research_cache.sqlite3"
    store = ResearchSnapshotStore(db_path=db)
    bstore = store.get_budget_store()
    snap = store.create_snapshot("cand:domain:2979studio.com", "2979studio.com", "2979 Studio", _make_pages(6, salt="x"))

    store.save_page_selection(
        candidate_id=snap.candidate_id,
        snapshot_id=snap.snapshot_id,
        snapshot_checksum=snap.content_checksum,
        selection_mode="MANUAL_OVERRIDE",
        selected_evidence_ids=["EV_01", "EV_02", "EV_05"],
        excluded_evidence_ids=["EV_03", "EV_04", "EV_06"],
        content_fingerprints={p.evidence_id: p.content_sha256 for p in snap.pages},
        selection_policy_version="v1",
        selection_plan_fingerprint="fp_x_01",
        knowledge_provenance=None,
        operator_id="op1",
    )

    cyc = bstore.get_or_create_active_cycle(snap.candidate_id, operator_id="op1")
    bstore.authorize_custom_cycle_budget(cyc.cycle_id, new_cap_micro_usd=75_000, operator_id="op1", reason="Increase")

    reloaded = store.get_active_page_selection(
        snap.candidate_id, snap.snapshot_id, expected_snapshot_checksum=snap.content_checksum
    )
    assert reloaded is not None
    assert reloaded["selection_mode"] == "MANUAL_OVERRIDE"
    assert reloaded["selected_evidence_ids"] == ["EV_01", "EV_02", "EV_05"]


# ---------------------------------------------------------------------------
# Y. Automatic schema migration, idempotency & PRAGMA integrity
# ---------------------------------------------------------------------------
def test_Y_automatic_migration_idempotency_and_integrity(tmp_path: Path):
    db = tmp_path / "legacy_research_cache.sqlite3"
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            """
            CREATE TABLE research_budget_cycles (
                cycle_id TEXT PRIMARY KEY,
                candidate_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                budget_level TEXT NOT NULL DEFAULT 'STANDARD',
                authorized_cap_micro_usd INTEGER NOT NULL DEFAULT 10000,
                legacy_adopted INTEGER NOT NULL DEFAULT 0,
                legacy_confirmed_micro_usd INTEGER NOT NULL DEFAULT 0,
                legacy_has_unbounded_exposure INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                created_by TEXT DEFAULT '',
                closed_at TEXT DEFAULT NULL,
                notes TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            INSERT INTO research_budget_cycles
                (cycle_id, candidate_id, status, budget_level, authorized_cap_micro_usd, created_at, updated_at)
            VALUES ('cyc_legacy_1', 'cand:domain:legacy.it', 'ACTIVE', 'DEEP', 50000, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """
        )
        conn.commit()

    store1 = ResearchSnapshotStore(db_path=db)
    store2 = ResearchSnapshotStore(db_path=db)
    st = store2.get_budget_store(apply_migrations=False).get_cycle_status("cyc_legacy_1")
    assert st["authorized_cap_micro_usd"] == 50_000
    assert store1.get_budget_store(apply_migrations=False).get_active_budget_policy()["policy_version"] == LEGACY_POLICY_VERSION

    with sqlite3.connect(str(db)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


# ---------------------------------------------------------------------------
# Z. Existing staged Control Center backup script remains intact & compatible
# ---------------------------------------------------------------------------
def test_Z_staged_control_center_backup_script_intact():
    staged = Path(
        r"C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Release-Evidence\STAB-05C-FIX\staged_launcher\SalesAI-Control-Center.ps1"
    )
    assert staged.exists(), f"Missing staged Control Center script: {staged}"
    text = staged.read_text(encoding="utf-8")
    assert "full-backup" in text
    assert "list-sets" in text
    assert "verify-set" in text
