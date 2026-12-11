"""
tests/test_gemini_cooldown_signal_preservation.py
Focused mocked QA for PHASE-02R-07B (Provider Cooldown Signal Preservation):
- HTTP 503 followed by budget denial preserves provider failure & activates cooldown
- Shared cooldown blocks another company using the same provider/model/key scope
- Pure financial rejection (pre-dispatch) does NOT activate provider cooldown
- Recovery probe after cooldown expiry, concurrent probe protection, and success clearing
- Durable reservations preserved (UNCERTAIN_USAGE on 503, no duplicate reservations)
- Non-Gemini provider behavior unchanged
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from sales_engine.llm_gateway.gemini_reliability import (
    GeminiCooldownRegistry,
    GeminiRetryPolicy,
    build_cooldown_scope_key,
)
from sales_engine.llm_gateway.contracts import LLMRequest
from sales_engine.llm_gateway.errors import LLMProviderUnavailableError
from sales_engine.llm_gateway.providers.openai_provider import OpenAIProvider
from sales_engine.research.company_analysis_service import (
    build_analysis_gateway,
    execute_company_analysis,
)
from sales_engine.research.research_budget import ResearchBudgetStore
from sales_engine.research.research_store import (
    PageEvidence,
    ResearchSnapshot,
    ResearchSnapshotStore,
)


class _FakeClock:
    def __init__(self, start_mono: float = 1000.0):
        self.mono = start_mono
        self.utc = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)

    def monotonic(self) -> float:
        return self.mono

    def now_utc(self) -> datetime:
        return self.utc

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.utc = self.utc + timedelta(seconds=seconds)


def _policy(cooldown_seconds: float = 60.0) -> GeminiRetryPolicy:
    return GeminiRetryPolicy(
        max_attempts=5,
        initial_backoff_seconds=1.0,
        backoff_multiplier=2.0,
        max_base_backoff_seconds=10.0,
        jitter_ratio=0.0,
        request_timeout_ceiling_seconds=30.0,
        total_deadline_seconds=120.0,
        cooldown_seconds=cooldown_seconds,
    )


def _make_req(
    *,
    retry_budget_check=None,
    attempt_reserve_fn=None,
    attempt_settle_fn=None,
) -> LLMRequest:
    meta: Dict[str, Any] = {}
    if retry_budget_check is not None:
        meta["retry_budget_check"] = retry_budget_check
    if attempt_reserve_fn is not None:
        meta["attempt_reserve_fn"] = attempt_reserve_fn
    if attempt_settle_fn is not None:
        meta["attempt_settle_fn"] = attempt_settle_fn
    return LLMRequest(
        task_id="company_research_13_field_extraction",
        prompt="Extract 13 fields",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        max_output_tokens=2500,
        timeout_seconds=30.0,
        metadata=meta,
    )


def test_01_http_503_followed_by_budget_denial_preserves_failure_and_activates_cooldown():
    clock = _FakeClock()
    reg = GeminiCooldownRegistry(monotonic_fn=clock.monotonic, now_utc_fn=clock.now_utc)
    calls: List[str] = []
    settled: List[tuple] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            503,
            headers={"Retry-After": "45", "x-request-id": "req_503_abc"},
            json={"error": {"message": "Service temporarily unavailable", "code": 503}},
        )

    prov = OpenAIProvider(
        provider_id="gemini",
        api_key="test-gemini-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model="gemini-3.5-flash-lite",
        transport=httpx.MockTransport(handler),
        retry_policy=_policy(cooldown_seconds=60.0),
        cooldown_registry=reg,
        monotonic_fn=clock.monotonic,
        sleep_fn=lambda s: clock.advance(s),
    )

    req = _make_req(
        attempt_reserve_fn=lambda attempt: (attempt == 1, f"res_{attempt}", {}),
        attempt_settle_fn=lambda rid, outcome, details: settled.append((rid, outcome, details)),
        retry_budget_check=lambda next_attempt: False,
    )

    with pytest.raises(LLMProviderUnavailableError) as exc_info:
        prov.generate(req)

    diag = exc_info.value.reliability_diagnostics
    assert len(calls) == 1
    assert diag["error_classification"] == "TRANSIENT_PROVIDER_UNAVAILABLE"
    assert diag["retry_exhaustion_reason"] == "FINANCIAL_BUDGET_EXHAUSTED"
    assert diag["attempts_made"] == 1
    assert diag["cooldown_active"] is True
    assert diag["next_eligible_retry_utc"] is not None
    assert diag["retry_after_seconds"] == 45.0
    assert diag["provider_request_id"] == "req_503_abc"
    assert settled == [("res_1", "UNCERTAIN_USAGE", {"reason": "TRANSIENT_PROVIDER_UNAVAILABLE"})]

    scope = build_cooldown_scope_key("gemini", "gemini-3.5-flash-lite", "test-gemini-key")
    st = reg.get_status(scope)
    assert st["cooldown_active"] is True
    assert st["reason"] == "TRANSIENT_PROVIDER_UNAVAILABLE"


def test_02_financial_only_rejection_does_not_activate_cooldown():
    clock = _FakeClock()
    reg = GeminiCooldownRegistry(monotonic_fn=clock.monotonic, now_utc_fn=clock.now_utc)
    calls: List[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50},
            },
        )

    prov = OpenAIProvider(
        provider_id="gemini",
        api_key="test-gemini-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model="gemini-3.5-flash-lite",
        transport=httpx.MockTransport(handler),
        retry_policy=_policy(),
        cooldown_registry=reg,
        monotonic_fn=clock.monotonic,
        sleep_fn=lambda s: clock.advance(s),
    )

    # Pure pre-dispatch financial rejection (no HTTP call made)
    req_denied = _make_req(
        attempt_reserve_fn=lambda attempt: (False, None, {"budget_exhaustion_reason": "RESEARCH_BUDGET_EXHAUSTED"}),
    )
    with pytest.raises(LLMProviderUnavailableError) as exc_info:
        prov.generate(req_denied)

    diag = exc_info.value.reliability_diagnostics
    assert len(calls) == 0
    assert diag["error_classification"] == "FINANCIAL_BUDGET_EXHAUSTED"
    assert diag["cooldown_active"] is False
    assert diag["next_eligible_retry_utc"] is None

    # Subsequent eligible request is NOT blocked by cooldown
    req_ok = _make_req(
        attempt_reserve_fn=lambda attempt: (True, "res_ok", {}),
        attempt_settle_fn=lambda rid, outcome, details: None,
    )
    resp = prov.generate(req_ok)
    assert len(calls) == 1
    assert resp.input_tokens == 100


def test_03_recovery_probe_concurrency_protection_and_success_clearing():
    clock = _FakeClock()
    reg = GeminiCooldownRegistry(monotonic_fn=clock.monotonic, now_utc_fn=clock.now_utc)
    mode = {"status": 503}
    calls = {"count": 0}
    probe_entered = threading.Event()
    release_probe = threading.Event()

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if mode["status"] == 503:
            return httpx.Response(503, json={"error": {"message": "Unavailable"}})
        probe_entered.set()
        release_probe.wait(timeout=2.0)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )

    prov = OpenAIProvider(
        provider_id="gemini",
        api_key="test-gemini-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model="gemini-3.5-flash-lite",
        transport=httpx.MockTransport(handler),
        retry_policy=_policy(cooldown_seconds=30.0),
        cooldown_registry=reg,
        monotonic_fn=clock.monotonic,
        sleep_fn=lambda s: clock.advance(s),
    )

    # Trigger 503 + budget stop -> enters 30s cooldown
    with pytest.raises(LLMProviderUnavailableError):
        prov.generate(
            _make_req(
                attempt_reserve_fn=lambda a: (a == 1, f"r{a}", {}),
                attempt_settle_fn=lambda *_: None,
                retry_budget_check=lambda *_: False,
            )
        )
    assert calls["count"] == 1

    # Advance past cooldown -> allow single recovery probe; concurrent request must be blocked
    clock.advance(31.0)
    mode["status"] = 200
    probe_result: Dict[str, Any] = {}

    def _run_probe():
        probe_result["resp"] = prov.generate(
            _make_req(
                attempt_reserve_fn=lambda a: (True, "r_probe", {}),
                attempt_settle_fn=lambda *_: None,
            )
        )

    t = threading.Thread(target=_run_probe)
    t.start()
    assert probe_entered.wait(timeout=2.0)

    # Concurrent request while probe in flight -> blocked with 0 HTTP calls
    with pytest.raises(LLMProviderUnavailableError) as conc_exc:
        prov.generate(
            _make_req(
                attempt_reserve_fn=lambda a: (True, "r_conc", {}),
                attempt_settle_fn=lambda *_: None,
            )
        )
    assert conc_exc.value.reliability_diagnostics["error_classification"] == "PROVIDER_COOLDOWN_ACTIVE"
    assert calls["count"] == 2  # only initial 503 + active probe

    release_probe.set()
    t.join(timeout=2.0)
    assert probe_result["resp"].input_tokens == 50

    # Cooldown is now cleared
    scope = build_cooldown_scope_key("gemini", "gemini-3.5-flash-lite", "test-gemini-key")
    assert reg.get_status(scope)["cooldown_active"] is False


def test_04_shared_cooldown_blocks_second_company_and_preserves_durable_reservations(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "shared-test-key")
    clock = _FakeClock()
    reg = GeminiCooldownRegistry(monotonic_fn=clock.monotonic, now_utc_fn=clock.now_utc)
    monkeypatch.setattr("sales_engine.llm_gateway.gemini_reliability.GLOBAL_GEMINI_COOLDOWN", reg)

    http_calls: List[str] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        http_calls.append("POST")
        return httpx.Response(503, json={"error": {"message": "Upstream 503"}})

    store = ResearchSnapshotStore(db_path=tmp_path / "rc.sqlite3")
    budget_store: ResearchBudgetStore = store.get_budget_store()

    def _snap(cid: str, sid: str, domain: str, name: str) -> ResearchSnapshot:
        return store.create_snapshot(
            candidate_id=cid,
            canonical_domain=domain,
            company_name=name,
            research_status="complete",
            pages=[
                PageEvidence(
                    evidence_id=f"ev_{sid}",
                    snapshot_id=sid,
                    requested_url=f"https://{domain}/services",
                    resolved_url=f"https://{domain}/services",
                    page_type="SERVICES",
                    http_status=200,
                    retrieval_status="FETCH_SUCCESS",
                    retrieved_at=clock.now_utc().isoformat(),
                    title=name,
                    meta_description="",
                    content_sha256="abc",
                    # ~23,500 chars -> ~6,375 input tokens -> ~5,663 micro-USD per attempt under STANDARD $0.010 cap
                    cleaned_text=("BIM engineering services and Revit automation. " * 500),
                )
            ],
        )

    s1 = _snap("cand:domain:fauche.com", "snap_fauche", "fauche.com", "GROUPE FAUCHE")
    s2 = _snap("cand:domain:loarchi.com", "snap_loarchi", "loarchi.com", "LYLIAN OLLIVIER")

    gw, _ = build_analysis_gateway(
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        api_key="shared-test-key",
        transport=httpx.MockTransport(handler),
    )

    # First company: 1 HTTP 503 -> budget blocks attempt 2 -> preserves UNCERTAIN_USAGE & activates cooldown
    rec1 = execute_company_analysis(
        snapshot=s1,
        candidate_id="cand:domain:fauche.com",
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        api_key="shared-test-key",
        require_auth=False,
        gateway_override=gw,
        operator_id="hamid",
    )
    assert rec1.status == "RESEARCH_BUDGET_EXHAUSTED", rec1.diagnostic_info
    assert len(http_calls) == 1, rec1.diagnostic_info
    assert "class=TRANSIENT_PROVIDER_UNAVAILABLE" in rec1.diagnostic_info
    assert "reason=FINANCIAL_BUDGET_EXHAUSTED" in rec1.diagnostic_info
    assert "cooldown=True" in rec1.diagnostic_info

    # Verify durable reservation is UNCERTAIN_USAGE and not duplicated
    st1 = budget_store.get_cycle_status(rec1.cycle_id)
    assert st1["unsettled_potential_micro_usd"] > 0
    assert st1["confirmed_cost_micro_usd"] == 0

    # Second company with same provider/model/key: blocked by shared cooldown BEFORE any HTTP call
    rec2 = execute_company_analysis(
        snapshot=s2,
        candidate_id="cand:domain:loarchi.com",
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        api_key="shared-test-key",
        require_auth=False,
        gateway_override=gw,
        operator_id="hamid",
    )
    assert len(http_calls) == 1  # ZERO additional HTTP calls!
    assert rec2.status == "FAILED"
    assert "class=PROVIDER_COOLDOWN_ACTIVE" in rec2.diagnostic_info
    assert "cooldown=True" in rec2.diagnostic_info


def test_05_transport_exception_and_non_gemini_provider_behavior():
    clock = _FakeClock()
    reg = GeminiCooldownRegistry(monotonic_fn=clock.monotonic, now_utc_fn=clock.now_utc)

    def gemini_err_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    gem_prov = OpenAIProvider(
        provider_id="gemini",
        api_key="k1",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model="gemini-3.5-flash-lite",
        transport=httpx.MockTransport(gemini_err_handler),
        retry_policy=_policy(cooldown_seconds=45.0),
        cooldown_registry=reg,
        monotonic_fn=clock.monotonic,
        sleep_fn=lambda s: clock.advance(s),
    )

    with pytest.raises(LLMProviderUnavailableError) as exc_info:
        gem_prov.generate(
            _make_req(
                attempt_reserve_fn=lambda a: (a == 1, f"r{a}", {}),
                attempt_settle_fn=lambda *_: None,
                retry_budget_check=lambda *_: False,
            )
        )
    assert exc_info.value.reliability_diagnostics["error_classification"] == "CONNECT_ERROR"
    assert exc_info.value.reliability_diagnostics["retry_exhaustion_reason"] == "FINANCIAL_BUDGET_EXHAUSTED"
    assert exc_info.value.reliability_diagnostics["cooldown_active"] is True

    # Non-Gemini provider (openai) does NOT use Gemini cooldown registry
    oa_calls = {"n": 0}

    def oa_handler(_request: httpx.Request) -> httpx.Response:
        oa_calls["n"] += 1
        return httpx.Response(503, json={"error": {"message": "OpenAI 503"}})

    oa_prov = OpenAIProvider(
        provider_id="openai",
        api_key="k-oa",
        base_url="https://api.openai.com/v1",
        allowed_hosts={"api.openai.com"},
        default_model="gpt-4o-mini",
        transport=httpx.MockTransport(oa_handler),
        cooldown_registry=reg,
    )
    oa_req = LLMRequest(
        task_id="website_extraction",
        prompt="hello",
        provider="openai",
        model="gpt-4o-mini",
        max_output_tokens=100,
    )
    with pytest.raises(LLMProviderUnavailableError) as oa_exc:
        oa_prov.generate(oa_req)
    assert oa_calls["n"] == 1
    assert not hasattr(oa_exc.value, "reliability_diagnostics")
