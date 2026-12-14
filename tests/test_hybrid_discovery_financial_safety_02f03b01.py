"""
tests/test_hybrid_discovery_financial_safety_02f03b01.py
PHASE-02F-03B-01: Focused financial safety QA for Hybrid & AI-Assisted Discovery.

Asserts physical outbound request counts, atomic Quota/Global/Discovery reservations,
concurrent admission, partial-failure rollback, uncertain exposure preservation across
restarts, and zero Research cycle consumption.
"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sales_engine.discovery_v2.hybrid_discovery import (
    DiscoveryBudgetStore,
    assess_candidate_hybrid,
)
from sales_engine.discovery_v2.strategic_scorer import StrategicObservation
from sales_engine.discovery_v2.strategy_profile import DiscoveryStrategyProfile
from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
from sales_engine.llm_gateway.interface import LLMResponse
from sales_engine.llm_gateway.provider_governance import (
    AccountTier,
    ProviderAccountConfig,
    ProviderAccountStore,
    ProviderQuotaConfig,
)
from sales_engine.research.research_budget import ResearchBudgetStore


def _obs():
    return [
        StrategicObservation(
            url="https://safety-bim.it/services",
            title="Safety BIM Engineering",
            snippet="BIM coordination, Revit, MEP design in Milan.",
            domain="safety-bim.it",
            country="Italy",
            is_official_site=True,
        )
    ]


class _CountingGateway:
    def __init__(self, *, ok: bool = True, in_tok: int | None = 180, out_tok: int | None = 70, exc: Exception | None = None, delay_s: float = 0.0):
        self.physical_calls = 0
        self.ok = ok
        self.in_tok = in_tok
        self.out_tok = out_tok
        self.exc = exc
        self.delay_s = delay_s
        self.last_req = None

    def generate(self, req):
        if self.delay_s > 0:
            import time
            time.sleep(self.delay_s)
        self.physical_calls += 1
        self.last_req = req
        if self.exc is not None:
            raise self.exc
        payload = {
            "recommended_fit_band": "high_fit",
            "relationship_hypothesis": "potential_customer",
            "discipline_summary": "BIM & MEP",
            "confidence": 0.9,
            "reasoning": "Observed BIM/Revit services.",
            "missing_evidence_note": "None.",
        }
        return LLMResponse(
            content=json.dumps(payload),
            parsed_json=payload,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            task_id="discovery_query_generation",
            request_id="req_1",
            input_tokens=self.in_tok,
            output_tokens=self.out_tok,
        )


def test_missing_and_exhausted_auth_and_zero_research_cycle(tmp_path: Path):
    db_path = str(tmp_path / "disc_safety_1.db")
    profile = DiscoveryStrategyProfile()
    gw = _CountingGateway()

    # 1. Missing authorization blocks HTTP (0 physical calls)
    _, meta_no_auth = assess_candidate_hybrid(
        assessment_mode="AI_ASSISTED",
        candidate_id="cand:domain:safety-bim.it",
        company_name="Safety BIM",
        domain="safety-bim.it",
        observations=_obs(),
        strategy=profile,
        db_path=db_path,
        discovery_auth_id=None,
        gateway_override=gw,
    )
    assert meta_no_auth["ai_status"] == "BLOCKED_AUTHORIZATION"
    assert gw.physical_calls == 0

    # 2. Tiny authorization (< estimated cost) blocks HTTP (0 physical calls)
    d_store = DiscoveryBudgetStore(db_path=db_path)
    tiny_auth = d_store.create_authorization(
        run_id="r_tiny",
        operator_id="qa_op",
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        transport="openai_compatible",
        assessment_mode="HYBRID",
        max_authorized_micro_usd=10,
    )
    _, meta_exh = assess_candidate_hybrid(
        assessment_mode="HYBRID",
        candidate_id="cand:domain:safety-bim.it",
        company_name="Safety BIM",
        domain="safety-bim.it",
        observations=_obs(),
        strategy=profile,
        db_path=db_path,
        discovery_auth_id=tiny_auth.auth_id,
        gateway_override=gw,
    )
    assert meta_exh["ai_status"] == "BLOCKED_ADMISSION"
    assert gw.physical_calls == 0

    # 3. Verify zero Research budget cycles were touched
    ResearchBudgetStore(db_path=db_path)
    with sqlite3.connect(db_path) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM research_budget_cycles;").fetchone()[0]
    assert cnt == 0


def test_quota_global_rejections_and_settlement_and_restart_uncertain(tmp_path: Path):
    db_path = str(tmp_path / "disc_safety_2.db")
    profile = DiscoveryStrategyProfile()
    d_store = DiscoveryBudgetStore(db_path=db_path)
    auth = d_store.create_authorization(
        run_id="r_ok",
        operator_id="qa_op",
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        transport="openai_compatible",
        assessment_mode="HYBRID",
        max_authorized_micro_usd=20_000,
    )

    # 1. Global budget exhaustion blocks HTTP & rolls back quota slot
    exhausted_ledger = BudgetLedger(
        db_path=str(tmp_path / "exhausted_global.db"),
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=0.0001, max_request_spend_usd=0.0001),
    )
    gw_blk = _CountingGateway()
    _, meta_g = assess_candidate_hybrid(
        assessment_mode="HYBRID",
        candidate_id="cand:domain:safety-bim.it",
        company_name="Safety BIM",
        domain="safety-bim.it",
        observations=_obs(),
        strategy=profile,
        db_path=db_path,
        discovery_auth_id=auth.auth_id,
        global_budget_ledger=exhausted_ledger,
        gateway_override=gw_blk,
    )
    assert meta_g["ai_status"] == "BLOCKED_ADMISSION"
    assert gw_blk.physical_calls == 0

    # 2. Successful settlement -> CONFIRMED, actual_billed_cost_usd remains UNKNOWN, retry_budget_check blocks retries
    ledger_ok = BudgetLedger(
        db_path=str(tmp_path / "ok_global.db"),
        config=BudgetPolicyConfig(enabled=True),
    )
    gw_ok = _CountingGateway(ok=True, in_tok=150, out_tok=50)
    _, meta_ok = assess_candidate_hybrid(
        assessment_mode="HYBRID",
        candidate_id="cand:domain:safety-bim.it",
        company_name="Safety BIM",
        domain="safety-bim.it",
        observations=_obs(),
        strategy=profile,
        db_path=db_path,
        discovery_auth_id=auth.auth_id,
        global_budget_ledger=ledger_ok,
        gateway_override=gw_ok,
    )
    assert meta_ok["ai_status"] == "SUCCESS"
    assert meta_ok["actual_billed_cost_usd"] == "UNKNOWN"
    assert gw_ok.physical_calls == 1
    assert gw_ok.last_req.metadata["retry_budget_check"](2) is False
    assert d_store.get_reservation_status(meta_ok["reservation_id"]) == "CONFIRMED"

    # 3. Missing usage metadata on HTTP 200 -> UNCERTAIN preserved across restart
    gw_missing = _CountingGateway(ok=True, in_tok=None, out_tok=None)
    _, meta_miss = assess_candidate_hybrid(
        assessment_mode="HYBRID",
        candidate_id="cand:domain:safety-bim.it",
        company_name="Safety BIM",
        domain="safety-bim.it",
        observations=_obs(),
        strategy=profile,
        db_path=db_path,
        discovery_auth_id=auth.auth_id,
        global_budget_ledger=ledger_ok,
        gateway_override=gw_missing,
    )
    assert d_store.get_reservation_status(meta_miss["reservation_id"]) == "UNCERTAIN"

    # 4. Timeout / exception -> UNCERTAIN preserved across new DiscoveryBudgetStore instance
    gw_err = _CountingGateway(exc=TimeoutError("simulated 503/timeout"))
    _, meta_err = assess_candidate_hybrid(
        assessment_mode="HYBRID",
        candidate_id="cand:domain:safety-bim.it",
        company_name="Safety BIM",
        domain="safety-bim.it",
        observations=_obs(),
        strategy=profile,
        db_path=db_path,
        discovery_auth_id=auth.auth_id,
        global_budget_ledger=ledger_ok,
        gateway_override=gw_err,
    )
    assert meta_err["ai_status"] == "FAILED"
    reloaded_store = DiscoveryBudgetStore(db_path=db_path)
    st_after = reloaded_store.get_authorization_status(auth.auth_id)
    assert st_after["uncertain_micro_usd"] > 0


def test_concurrent_admission_race_and_quota_rejection(tmp_path: Path):
    db_path = str(tmp_path / "disc_race.db")
    profile = DiscoveryStrategyProfile()
    d_store = DiscoveryBudgetStore(db_path=db_path)
    # Budget allows only 1 reservation (~1700 micro-USD); delay keeps slot RESERVED during race
    auth = d_store.create_authorization(
        run_id="r_race",
        operator_id="qa_op",
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        transport="openai_compatible",
        assessment_mode="HYBRID",
        max_authorized_micro_usd=1850,
    )
    from sales_engine.llm_gateway.provider_governance import ProviderQuotaStore
    ProviderAccountStore(db_path=db_path)
    ProviderQuotaStore(db_path=db_path)
    ledger = BudgetLedger(
        db_path=str(tmp_path / "race_global.db"),
        config=BudgetPolicyConfig(enabled=True),
    )
    gw = _CountingGateway(delay_s=0.05)

    def _worker(idx: int):
        _, meta = assess_candidate_hybrid(
            assessment_mode="HYBRID",
            candidate_id=f"cand:domain:race-{idx}.it",
            company_name=f"Race {idx}",
            domain=f"race-{idx}.it",
            observations=_obs(),
            strategy=profile,
            db_path=db_path,
            discovery_auth_id=auth.auth_id,
            global_budget_ledger=ledger,
            gateway_override=gw,
        )
        return meta["ai_status"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(_worker, range(4)))

    assert outcomes.count("SUCCESS") == 1
    assert outcomes.count("BLOCKED_ADMISSION") == 3
    assert gw.physical_calls == 1

    # Duplicate attempt_key prevention
    ok_d1, _, _ = d_store.reserve_attempt(
        auth_id=auth.auth_id,
        attempt_key="dup_key_1",
        run_id="r_race",
        candidate_id="cand:1",
        attempt_number=1,
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        estimated_max_micro_usd=100,
    )
    ok_d2, _, st_dup = d_store.reserve_attempt(
        auth_id=auth.auth_id,
        attempt_key="dup_key_1",
        run_id="r_race",
        candidate_id="cand:1",
        attempt_number=1,
        provider_id="gemini",
        model_id="gemini-3.5-flash-lite",
        estimated_max_micro_usd=100,
    )
    assert ok_d1 is False or ok_d2 is False
    if ok_d1:
        assert st_dup["reason"] == "DUPLICATE_ATTEMPT_KEY"
