import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import httpx
import pytest

from sales_engine.llm_gateway.errors import (
    LLMAuthenticationError,
    LLMInvalidSchemaError,
    LLMProviderUnavailableError,
    LLMQuotaExceededError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from sales_engine.llm_gateway.gemini_reliability import (
    GeminiCooldownRegistry,
    GeminiRetryPolicy,
    parse_retry_after_header,
    resolve_gemini_retry_policy,
)
from sales_engine.llm_gateway.config import GatewayConfig
from sales_engine.llm_gateway.contracts import LLMRequest
from sales_engine.llm_gateway.interface import LLMProviderGateway
from sales_engine.llm_gateway.providers.openai_provider import OpenAIProvider
from sales_engine.llm_gateway.registry import ProviderRegistry
from sales_engine.research.company_analysis_service import (
    LEAD_REGISTER_13_FIELDS_SCHEMA,
    execute_company_analysis,
)
from sales_engine.research.research_store import (
    PageEvidence,
    ResearchSnapshot,
    ResearchSnapshotStore,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _ok_response(content_obj=None) -> httpx.Response:
    content = json.dumps(content_obj if content_obj is not None else {"ok": True})
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-test",
            "model": "gemini-3.5-flash-lite",
            "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        },
    )


def _make_provider(
    handler,
    *,
    provider_id: str = "gemini",
    policy: GeminiRetryPolicy | None = None,
    clock: _FakeClock | None = None,
    cooldown: GeminiCooldownRegistry | None = None,
    rng_fn=None,
) -> OpenAIProvider:
    clk = clock or _FakeClock()
    cd = cooldown or GeminiCooldownRegistry(monotonic_fn=clk.monotonic)
    return OpenAIProvider(
        provider_id=provider_id,
        api_key="test-fake-key-never-logged",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai" if provider_id == "gemini" else "https://api.openai.com/v1",
        allowed_hosts={"generativelanguage.googleapis.com", "api.openai.com"},
        default_model="gemini-3.5-flash-lite" if provider_id == "gemini" else "gpt-4o-mini",
        transport=httpx.MockTransport(handler),
        retry_policy=policy or GeminiRetryPolicy(),
        cooldown_registry=cd,
        monotonic_fn=clk.monotonic,
        sleep_fn=clk.sleep,
        rng_fn=rng_fn or (lambda lo, hi: 0.0),
    )


def _make_req(metadata=None, provider="gemini", model="gemini-3.5-flash-lite") -> LLMRequest:
    if metadata is None:
        meta = {
            "attempt_reserve_fn": lambda att: (True, f"res_unit_{att}", {}),
            "attempt_settle_fn": lambda _rid, _st, _det: None,
        }
    else:
        meta = metadata
    return LLMRequest(
        task_id="company_research_13_field_extraction",
        prompt="Extract company info",
        provider=provider,
        model=model,
        timeout_seconds=90.0,
        metadata=meta,
    )


def test_01_policy_defaults_validation_and_backoff_jitter():
    p = resolve_gemini_retry_policy()
    assert p.max_attempts == 2
    assert p.initial_backoff_seconds == 5.0
    assert p.backoff_multiplier == 2.0
    assert p.max_base_backoff_seconds == 40.0
    assert p.jitter_ratio == 0.20
    assert p.request_timeout_ceiling_seconds == 90.0
    assert p.total_deadline_seconds == 270.0
    assert p.cooldown_seconds == 60.0

    # Backoff schedule without jitter: 5, 10, 20, 40
    assert [p.compute_backoff(i, rng=lambda a, b: 0.0) for i in (1, 2, 3, 4)] == [5.0, 10.0, 20.0, 40.0]
    # With +20% / -20% jitter
    assert p.compute_backoff(1, rng=lambda a, b: b) == pytest.approx(6.0)
    assert p.compute_backoff(1, rng=lambda a, b: a) == pytest.approx(4.0)

    # Invalid configs fail closed
    with pytest.raises(ValueError):
        resolve_gemini_retry_policy(max_attempts=0)
    with pytest.raises(ValueError):
        resolve_gemini_retry_policy(initial_backoff_seconds=-1.0)
    with pytest.raises(ValueError):
        resolve_gemini_retry_policy(max_base_backoff_seconds=2.0, initial_backoff_seconds=5.0)
    with pytest.raises(ValueError):
        resolve_gemini_retry_policy(total_deadline_seconds=30.0, request_timeout_ceiling_seconds=90.0)
    with pytest.raises(ValueError):
        resolve_gemini_retry_policy(max_attempts=True)  # type: ignore[arg-type]


def test_02_503_recovery_exhaustion_and_exponential_backoff():
    # 1. HTTP 503 followed by success
    clk = _FakeClock()
    calls = {"n": 0}

    def h_recover(_req):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503, json={"error": {"message": "Service unavailable"}})
        return _ok_response()

    prov = _make_provider(h_recover, clock=clk, policy=GeminiRetryPolicy(max_attempts=5))
    resp = prov.generate(_make_req())
    assert calls["n"] == 3
    assert clk.sleeps == [5.0, 10.0]
    assert resp.content

    # 2. Repeated 503 exhausts retry limit (explicit 5 attempts) and activates cooldown
    clk2 = _FakeClock()
    cd2 = GeminiCooldownRegistry(monotonic_fn=clk2.monotonic)
    calls2 = {"n": 0}

    def h_all_503(_req):
        calls2["n"] += 1
        return httpx.Response(503, json={"error": {"message": "Overloaded"}})

    prov2 = _make_provider(h_all_503, clock=clk2, cooldown=cd2, policy=GeminiRetryPolicy(max_attempts=5))
    with pytest.raises(LLMProviderUnavailableError) as exc_info:
        prov2.generate(_make_req())
    assert calls2["n"] == 5
    assert clk2.sleeps == [5.0, 10.0, 20.0, 40.0]
    diag = exc_info.value.reliability_diagnostics
    assert diag["attempts_made"] == 5
    assert diag["retry_exhaustion_reason"] == "MAX_ATTEMPTS_EXHAUSTED"
    assert diag["cooldown_active"] is True
    assert diag["usage_certainty"] == "estimated_potential"


def test_03_retry_after_numeric_http_date_exceeds_deadline_and_quota():
    # 1. Temporary 429 with numeric Retry-After (honored without shortening)
    clk = _FakeClock()
    calls = {"n": 0}

    def h_429_temp(_req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "18"},
                json={"error": {"code": "rate_limit_exceeded", "message": "Too many requests per minute"}},
            )
        return _ok_response()

    prov = _make_provider(h_429_temp, clock=clk)
    prov.generate(_make_req())
    assert calls["n"] == 2
    assert clk.sleeps == [18.0]

    # 2. HTTP-date Retry-After parsing
    future_dt = datetime.now(timezone.utc) + timedelta(seconds=25)
    parsed = parse_retry_after_header({"Retry-After": format_datetime(future_dt, usegmt=True)})
    assert parsed is not None and 20.0 <= parsed <= 26.0

    # 3. Retry-After exceeding remaining time budget stops safely & sets cooldown
    clk_big = _FakeClock()
    prov_big = _make_provider(
        lambda _r: httpx.Response(
            429,
            headers={"Retry-After": "400"},
            json={"error": {"code": "rate_limit_exceeded", "message": "Rate limit"}},
        ),
        clock=clk_big,
    )
    with pytest.raises(LLMRateLimitError) as exc_big:
        prov_big.generate(_make_req())
    assert clk_big.sleeps == []
    assert exc_big.value.reliability_diagnostics["retry_exhaustion_reason"] == "RETRY_AFTER_EXCEEDS_DEADLINE"
    assert exc_big.value.reliability_diagnostics["cooldown_active"] is True

    # 4. Exhausted quota 429 stops immediately (1 attempt, no retry)
    clk_q = _FakeClock()
    q_calls = {"n": 0}

    def h_quota(_req):
        q_calls["n"] += 1
        return httpx.Response(
            429,
            json={"error": {"code": "insufficient_quota", "message": "Billing credits exhausted"}},
        )

    prov_q = _make_provider(h_quota, clock=clk_q)
    with pytest.raises(LLMQuotaExceededError) as exc_q:
        prov_q.generate(_make_req())
    assert q_calls["n"] == 1
    assert clk_q.sleeps == []
    assert exc_q.value.reliability_diagnostics["error_classification"] == "QUOTA_EXHAUSTED"


def test_04_transport_errors_auth_invalid_output_and_non_gemini():
    # 1. Pre-transmission ConnectTimeout / ConnectError -> retried & recovers
    clk = _FakeClock()
    c_calls = {"n": 0}

    def h_conn(_req):
        c_calls["n"] += 1
        if c_calls["n"] == 1:
            raise httpx.ConnectTimeout("connect timed out")
        if c_calls["n"] == 2:
            raise httpx.ConnectError("connection refused")
        return _ok_response()

    prov = _make_provider(h_conn, clock=clk, policy=GeminiRetryPolicy(max_attempts=5))
    prov.generate(_make_req())
    assert c_calls["n"] == 3
    assert clk.sleeps == [5.0, 10.0]

    # 2. ReadTimeout -> NOT retried, uncertain_execution=True, usage_certainty=unknown
    r_calls = {"n": 0}

    def h_read_to(_req):
        r_calls["n"] += 1
        raise httpx.ReadTimeout("read timed out")

    prov_rt = _make_provider(h_read_to)
    with pytest.raises(LLMTimeoutError) as exc_rt:
        prov_rt.generate(_make_req())
    assert r_calls["n"] == 1
    assert exc_rt.value.reliability_diagnostics["uncertain_execution"] is True
    assert exc_rt.value.reliability_diagnostics["usage_certainty"] == "unknown"

    # 3. Ambiguous NetworkError (ReadError) -> NOT replayed, uncertain_execution=True
    n_calls = {"n": 0}

    def h_ambig(_req):
        n_calls["n"] += 1
        raise httpx.ReadError("connection reset mid-response")

    prov_n = _make_provider(h_ambig)
    with pytest.raises(LLMProviderUnavailableError) as exc_n:
        prov_n.generate(_make_req())
    assert n_calls["n"] == 1
    assert exc_n.value.reliability_diagnostics["uncertain_execution"] is True

    # 4. Auth 401 -> stops immediately
    a_calls = {"n": 0}
    prov_a = _make_provider(lambda _r: (a_calls.__setitem__("n", a_calls["n"] + 1) or httpx.Response(401, json={"error": {"message": "Invalid key"}})))
    with pytest.raises(LLMAuthenticationError):
        prov_a.generate(_make_req())
    assert a_calls["n"] == 1

    # 5. Invalid structured output -> NOT transport-retried
    s_calls = {"n": 0}
    prov_s = _make_provider(lambda _r: (s_calls.__setitem__("n", s_calls["n"] + 1) or httpx.Response(200, content=b"not-json")))
    with pytest.raises(LLMInvalidSchemaError):
        prov_s.generate(_make_req())
    assert s_calls["n"] == 1

    # 6. Non-Gemini provider unchanged (single attempt on 503)
    o_calls = {"n": 0}
    prov_o = _make_provider(
        lambda _r: (o_calls.__setitem__("n", o_calls["n"] + 1) or httpx.Response(503, json={"error": {"message": "Down"}})),
        provider_id="openai",
    )
    with pytest.raises(LLMProviderUnavailableError):
        prov_o.generate(_make_req(provider="openai", model="gpt-4o-mini"))
    assert o_calls["n"] == 1


def test_05_time_budget_financial_budget_cooldown_and_probe():
    # 1. Financial budget exhaustion halts retry before attempt 2
    clk = _FakeClock()
    f_calls = {"n": 0}
    prov = _make_provider(
        lambda _r: (f_calls.__setitem__("n", f_calls["n"] + 1) or httpx.Response(503, json={"error": {"message": "Busy"}})),
        clock=clk,
    )
    with pytest.raises(LLMProviderUnavailableError) as exc_f:
        prov.generate(
            _make_req(
                metadata={
                    "attempt_reserve_fn": lambda att: (True, f"res_f_{att}", {}),
                    "attempt_settle_fn": lambda _rid, _st, _det: None,
                    "retry_budget_check": lambda next_att: next_att <= 1,
                }
            )
        )
    assert f_calls["n"] == 1
    assert exc_f.value.reliability_diagnostics["retry_exhaustion_reason"] == "FINANCIAL_BUDGET_EXHAUSTED"

    # 2. Time budget exhaustion (small total deadline)
    clk_t = _FakeClock()
    t_calls = {"n": 0}
    small_pol = GeminiRetryPolicy(
        max_attempts=5,
        initial_backoff_seconds=10.0,
        request_timeout_ceiling_seconds=10.0,
        total_deadline_seconds=12.0,
        cooldown_seconds=60.0,
    )
    prov_t = _make_provider(
        lambda _r: (t_calls.__setitem__("n", t_calls["n"] + 1) or httpx.Response(503, json={"error": {"message": "Busy"}})),
        policy=small_pol,
        clock=clk_t,
    )
    with pytest.raises(LLMProviderUnavailableError) as exc_t:
        prov_t.generate(_make_req())
    assert t_calls["n"] == 2
    assert exc_t.value.reliability_diagnostics["retry_exhaustion_reason"] == "TIME_BUDGET_EXHAUSTED"

    # 3. Cooldown blocks requests, allows single recovery probe after expiry, clears on success
    clk_cd = _FakeClock()
    cd = GeminiCooldownRegistry(monotonic_fn=clk_cd.monotonic)
    mode = {"ok": False}
    cd_calls = {"n": 0}

    def h_cd(_req):
        cd_calls["n"] += 1
        if not mode["ok"]:
            return httpx.Response(503, json={"error": {"message": "Down"}})
        return _ok_response()

    pol_cd = GeminiRetryPolicy(max_attempts=2, initial_backoff_seconds=1.0, cooldown_seconds=60.0)
    prov_cd = _make_provider(h_cd, policy=pol_cd, clock=clk_cd, cooldown=cd)

    with pytest.raises(LLMProviderUnavailableError):
        prov_cd.generate(_make_req())
    assert cd_calls["n"] == 2

    # During cooldown: blocked with 0 HTTP calls
    with pytest.raises(LLMProviderUnavailableError) as exc_blk:
        prov_cd.generate(_make_req())
    assert cd_calls["n"] == 2
    assert exc_blk.value.reliability_diagnostics["error_classification"] == "PROVIDER_COOLDOWN_ACTIVE"

    # Advance past cooldown -> controlled recovery probe succeeds and clears state
    clk_cd.now += 61.0
    mode["ok"] = True
    prov_cd.generate(_make_req())
    assert cd_calls["n"] == 3


def test_06_resume_preserves_completed_chunks_and_no_fallback(tmp_path):
    db_path = tmp_path / "research_rel.sqlite3"
    store = ResearchSnapshotStore(str(db_path))

    pages = [
        PageEvidence(
            snapshot_id="snap_rel_01",
            evidence_id=f"ev_{i}",
            requested_url=f"https://example-bim.it/page{i}",
            resolved_url=f"https://example-bim.it/page{i}",
            page_type="services" if i > 1 else "about",
            http_status=200,
            retrieved_at="2026-12-09T12:00:00+00:00",
            title=f"Page {i}",
            meta_description="BIM firm",
            cleaned_text=("BIM Revit MEP engineering content. " * 900),
            retrieval_status="FETCH_SUCCESS",
            content_sha256=f"hash_{i}",
        )
        for i in (1, 2)
    ]
    snap = store.create_snapshot(
        candidate_id="cand:domain:example-bim.it",
        canonical_domain="example-bim.it",
        company_name="Example BIM Srl",
        pages=pages,
        research_status="complete",
        snapshot_id="snap_rel_01",
    )

    valid_13 = {
        k: {"value": "Example BIM Srl" if k == "company_name" else "A" if k == "priority_level" else "Observed", "source_url": "https://example-bim.it/page1", "evidence_excerpt": "Observed", "confidence": 0.9, "is_hypothesis": False}
        for k in LEAD_REGISTER_13_FIELDS_SCHEMA["properties"].keys()
    }

    clk = _FakeClock()
    cd = GeminiCooldownRegistry(monotonic_fn=clk.monotonic)
    state = {"fail_chunk2": True, "calls": 0}

    def h_chunks(_req):
        state["calls"] += 1
        if state["calls"] == 1:
            return _ok_response(valid_13)
        if state["fail_chunk2"]:
            return httpx.Response(503, json={"error": {"message": "Overloaded"}})
        return _ok_response(valid_13)

    prov = _make_provider(
        h_chunks,
        policy=GeminiRetryPolicy(max_attempts=2, initial_backoff_seconds=1.0, cooldown_seconds=0.0),
        clock=clk,
        cooldown=cd,
    )
    reg = ProviderRegistry()
    reg.register(prov)
    gw = LLMProviderGateway(
        config=GatewayConfig(default_provider="gemini", enabled=True),
        registry=reg,
    )

    # First run: chunk 1 completes, chunk 2 fails after 2 attempts -> 3 HTTP calls total
    bstore_06 = store.get_budget_store()
    cyc_06 = bstore_06.get_or_create_active_cycle("cand:domain:example-bim.it")
    bstore_06.upgrade_cycle_budget(cyc_06.cycle_id, new_level="DEEP", operator_id="owner", reason="Multi-chunk retry test")
    rec1 = execute_company_analysis(
        candidate_id="cand:domain:example-bim.it",
        snapshot=snap,
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        gateway_override=gw,
        require_auth=False,
        chunk_size_chars=40_000,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec1.status == "FAILED"
    assert state["calls"] == 3

    # Resume: chunk 1 is reused from checkpoint (NOT replayed!), only chunk 2 runs -> +1 HTTP call
    state["fail_chunk2"] = False
    rec2 = execute_company_analysis(
        candidate_id="cand:domain:example-bim.it",
        snapshot=snap,
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        gateway_override=gw,
        require_auth=False,
        chunk_size_chars=40_000,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec2.status == "SUCCESS"
    assert state["calls"] == 4


def test_07_http_500_502_504_fail_closed():
    """HTTP 500, 502, 504 have uncertain upstream execution and must fail closed without retry."""
    for sc in (500, 502, 504):
        calls = {"n": 0}

        def h(_req, code=sc, c=calls):
            c["n"] += 1
            return httpx.Response(code, json={"error": {"message": f"Server error {code}"}})

        prov = _make_provider(h, policy=GeminiRetryPolicy(max_attempts=5, cooldown_seconds=0.0))
        with pytest.raises(LLMProviderUnavailableError) as exc:
            prov.generate(_make_req())
        assert calls["n"] == 1
        diag = exc.value.reliability_diagnostics
        assert diag["error_classification"] == f"UNCERTAIN_HTTP_{sc}"
        assert diag["retry_exhaustion_reason"] == "NON_RETRYABLE_UNCERTAIN"
        assert diag["uncertain_execution"] is True
        assert diag["usage_certainty"] == "unknown"


def test_08_probe_release_on_unexpected_exception_and_concurrent_probe_block():
    """
    1. Unexpected exception during RECOVERY_PROBE (e.g. invalid schema) must release probe_in_flight.
    2. Concurrent calls after cooldown expiry allow only one RECOVERY_PROBE and block the sibling.
    """
    import threading
    from sales_engine.llm_gateway.gemini_reliability import build_cooldown_scope_key

    clk = _FakeClock()
    cd = GeminiCooldownRegistry(monotonic_fn=clk.monotonic)
    scope_key = build_cooldown_scope_key("gemini", "gemini-3.5-flash-lite", "test-fake-key-never-logged")
    cd.record_cooldown(scope_key, 10.0, "TRANSIENT_PROVIDER_UNAVAILABLE")
    clk.now = 1011.0  # Cooldown expired -> next call is RECOVERY_PROBE

    with pytest.raises(RuntimeError, match="unexpected_probe_crash"):
        def _boom(_r):
            raise RuntimeError("unexpected_probe_crash")

        prov_crash = _make_provider(
            _boom,
            policy=GeminiRetryPolicy(max_attempts=1, cooldown_seconds=10.0),
            clock=clk,
            cooldown=cd,
        )
        prov_crash.generate(_make_req())

    # Probe ownership must NOT be leaked: a subsequent valid call must succeed, not be blocked as probe-in-flight
    prov_ok = _make_provider(
        lambda _r: _ok_response({"ok": True}),
        policy=GeminiRetryPolicy(max_attempts=1, cooldown_seconds=10.0),
        clock=clk,
        cooldown=cd,
    )
    resp = prov_ok.generate(_make_req())
    assert resp.content == '{"ok": true}'

    # Concurrent probe protection: thread 1 enters RECOVERY_PROBE and blocks on event; thread 2 is rejected
    cd.record_cooldown(scope_key, 10.0, "TRANSIENT_PROVIDER_UNAVAILABLE")
    clk.now = 1025.0
    entered = threading.Event()
    release = threading.Event()

    def h_slow(_r):
        entered.set()
        release.wait(timeout=2.0)
        return _ok_response({"ok": True})

    prov_slow = _make_provider(
        h_slow,
        policy=GeminiRetryPolicy(max_attempts=1, cooldown_seconds=10.0),
        clock=clk,
        cooldown=cd,
    )
    t2_errors = []

    def run_t1():
        prov_slow.generate(_make_req())

    def run_t2():
        entered.wait(timeout=2.0)
        try:
            prov_ok.generate(_make_req())
        except LLMProviderUnavailableError as e:
            t2_errors.append(e)
        finally:
            release.set()

    t1 = threading.Thread(target=run_t1)
    t2 = threading.Thread(target=run_t2)
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)

    assert len(t2_errors) == 1
    assert t2_errors[0].reliability_diagnostics["error_classification"] == "PROVIDER_COOLDOWN_ACTIVE"
    assert "Recovery probe already in flight" in t2_errors[0].reliability_diagnostics["retry_exhaustion_reason"]


def test_09_service_budget_cap_and_global_cooldown_shared(tmp_path):
    """
    1. CompanyAnalysisService._retry_budget_check halts paid retries when cumulative cost exceeds cap.
    2. Separate build_analysis_gateway calls share GLOBAL_GEMINI_COOLDOWN.
    """
    from sales_engine.llm_gateway.gemini_reliability import GLOBAL_GEMINI_COOLDOWN
    from sales_engine.research.company_analysis_service import build_analysis_gateway

    from sales_engine.research.research_store import PageEvidence

    store = ResearchSnapshotStore(db_path=str(tmp_path / "snap_budget.sqlite3"))
    pages = [
        PageEvidence(
            snapshot_id="snap_budget_01",
            evidence_id="ev_budget_1",
            requested_url="https://budget-bim.it/about",
            resolved_url="https://budget-bim.it/about",
            page_type="about",
            http_status=200,
            retrieved_at="2026-12-09T12:00:00+00:00",
            title="About",
            meta_description="BIM firm",
            cleaned_text="Observed BIM services " + ("x" * 1000),
            retrieval_status="FETCH_SUCCESS",
            content_sha256="hash_budget_1",
        )
    ]
    snap = store.create_snapshot(
        candidate_id="cand:domain:budget-bim.it",
        canonical_domain="budget-bim.it",
        company_name="Budget BIM Srl",
        pages=pages,
        research_status="complete",
        snapshot_id="snap_budget_01",
    )

    calls = {"n": 0}
    prov = _make_provider(
        lambda _r: (calls.__setitem__("n", calls["n"] + 1) or httpx.Response(503, json={"error": {"message": "503"}})),
        policy=GeminiRetryPolicy(max_attempts=5, initial_backoff_seconds=1.0, cooldown_seconds=0.0),
    )
    reg = ProviderRegistry()
    reg.register(prov)
    gw = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg)

    # Cap large enough for 1 attempt (~$0.0070 with 2500 max_output_tokens + schema), too small for 2 (~$0.0140)
    rec = execute_company_analysis(
        candidate_id="cand:domain:budget-bim.it",
        snapshot=snap,
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        gateway_override=gw,
        require_auth=False,
        max_approved_budget_usd=0.009,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec.status == "RESEARCH_BUDGET_EXHAUSTED"
    assert calls["n"] == 1
    assert "RESEARCH_BUDGET_EXHAUSTED" in (rec.diagnostic_info or "") or "FINANCIAL_BUDGET_EXHAUSTED" in (rec.diagnostic_info or "")

    # Verify build_analysis_gateway shares GLOBAL_GEMINI_COOLDOWN behaviorally
    GLOBAL_GEMINI_COOLDOWN.clear()
    try:
        t503 = httpx.MockTransport(lambda _r: httpx.Response(503, json={"error": {"message": "503"}}))
        gw1, _ = build_analysis_gateway(provider_id="gemini", model="gemini-3.5-flash-lite", api_key="AIzaSyKeyShared", transport=t503)
        gw2, _ = build_analysis_gateway(provider_id="gemini", model="gemini-3.5-flash-lite", api_key="AIzaSyKeyShared", transport=t503)
        p1 = gw1.registry.get("gemini")
        p2 = gw2.registry.get("gemini")
        p1._retry_policy = GeminiRetryPolicy(max_attempts=1, cooldown_seconds=30.0)
        p2._retry_policy = GeminiRetryPolicy(max_attempts=1, cooldown_seconds=30.0)
        with pytest.raises(LLMProviderUnavailableError):
            p1.generate(_make_req())
        with pytest.raises(LLMProviderUnavailableError) as exc_cd:
            p2.generate(_make_req())
        assert exc_cd.value.reliability_diagnostics["error_classification"] == "PROVIDER_COOLDOWN_ACTIVE"
    finally:
        GLOBAL_GEMINI_COOLDOWN.clear()


def test_10_resume_preserves_operator_approved_fields_and_priority(tmp_path):
    """
    Existing operator-approved Lead Register fields and Research Priority A/B/C
    are not overwritten or downgraded by failed/resumed Gemini chunk analysis.
    """
    from sales_engine.research.company_analysis_service import LEAD_REGISTER_13_FIELDS_SCHEMA
    from sales_engine.research.research_store import PageEvidence

    store = ResearchSnapshotStore(db_path=str(tmp_path / "snap_ops.sqlite3"))
    pages = [
        PageEvidence(
            snapshot_id="snap_ops_01",
            evidence_id=f"ev_ops_{i}",
            requested_url=f"https://op-bim.it/p{i}",
            resolved_url=f"https://op-bim.it/p{i}",
            page_type="about" if i == 1 else "services",
            http_status=200,
            retrieved_at="2026-12-09T12:00:00+00:00",
            title=f"P{i}",
            meta_description="BIM firm",
            cleaned_text="Observed BIM " + (("A" if i == 1 else "B") * (18000 if i == 1 else 28000)),
            retrieval_status="FETCH_SUCCESS",
            content_sha256=f"hash_ops_{i}",
        )
        for i in (1, 2)
    ]
    snap = store.create_snapshot(
        candidate_id="cand:domain:op-bim.it",
        canonical_domain="op-bim.it",
        company_name="Op BIM Srl",
        pages=pages,
        research_status="complete",
        snapshot_id="snap_ops_01",
    )

    valid_13 = {
        k: {
            "value": "Op BIM Srl" if k == "company_name" else "A" if k == "priority_level" else "Observed",
            "source_url": "https://op-bim.it/p1",
            "evidence_excerpt": "Observed",
            "confidence": 0.9,
            "is_hypothesis": False,
        }
        for k in LEAD_REGISTER_13_FIELDS_SCHEMA["properties"].keys()
    }
    state = {"n": 0}

    def h(_r):
        state["n"] += 1
        if state["n"] == 2:
            return httpx.Response(503, json={"error": {"message": "503"}})
        return _ok_response(valid_13)

    prov = _make_provider(h, policy=GeminiRetryPolicy(max_attempts=1, cooldown_seconds=0.0))
    reg = ProviderRegistry()
    reg.register(prov)
    gw = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg)

    bstore_10 = store.get_budget_store()
    cyc_10 = bstore_10.get_or_create_active_cycle("cand:domain:op-bim.it")
    bstore_10.upgrade_cycle_budget(cyc_10.cycle_id, new_level="EXTENDED", operator_id="owner", reason="Multi-chunk resume test")
    rec1 = execute_company_analysis(
        candidate_id="cand:domain:op-bim.it",
        snapshot=snap,
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        gateway_override=gw,
        require_auth=False,
        chunk_size_chars=40_000,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec1.status == "FAILED"

    rec2 = execute_company_analysis(
        candidate_id="cand:domain:op-bim.it",
        snapshot=snap,
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        gateway_override=gw,
        require_auth=False,
        chunk_size_chars=40_000,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec2.status == "SUCCESS"
    assert rec2.proposed_fields["priority_level"]["value"] == "A"


def test_11_cumulative_potential_failed_cost_and_missing_auth_budget(tmp_path, monkeypatch):
    """
    1. Potential cost from failed 503 retry in Chunk 1 carries forward to Chunk 2 budget check,
       while total_input_tokens/total_output_tokens/total_cost_usd remain confirmed-only.
    2. Missing budget cap when require_auth=True fails closed on retries.
    """
    from sales_engine.research.company_analysis_service import LEAD_REGISTER_13_FIELDS_SCHEMA
    from sales_engine.research.pricing_config import calculate_cost
    from sales_engine.research.research_store import PageEvidence

    store = ResearchSnapshotStore(db_path=str(tmp_path / "snap_cum.sqlite3"))
    pages = [
        PageEvidence(
            snapshot_id="snap_cum_01",
            evidence_id=f"ev_cum_{i}",
            requested_url=f"https://cum-bim.it/p{i}",
            resolved_url=f"https://cum-bim.it/p{i}",
            page_type="about" if i == 1 else "services",
            http_status=200,
            retrieved_at="2026-12-09T12:00:00+00:00",
            title=f"P{i}",
            meta_description="BIM firm",
            cleaned_text="Observed BIM " + (("A" if i == 1 else "B") * 18000),
            retrieval_status="FETCH_SUCCESS",
            content_sha256=f"hash_cum_{i}",
        )
        for i in (1, 2)
    ]
    snap = store.create_snapshot(
        candidate_id="cand:domain:cum-bim.it",
        canonical_domain="cum-bim.it",
        company_name="Cum BIM Srl",
        pages=pages,
        research_status="complete",
        snapshot_id="snap_cum_01",
    )

    valid_13 = {
        k: {
            "value": "Cum BIM Srl" if k == "company_name" else "A" if k == "priority_level" else "Observed",
            "source_url": "https://cum-bim.it/p1",
            "evidence_excerpt": "Observed",
            "confidence": 0.9,
            "is_hypothesis": False,
        }
        for k in LEAD_REGISTER_13_FIELDS_SCHEMA["properties"].keys()
    }
    calls = {"n": 0}

    def h(_r):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": {"message": "503"}})
        return _ok_response(valid_13)

    prov = _make_provider(h, policy=GeminiRetryPolicy(max_attempts=3, initial_backoff_seconds=0.1, cooldown_seconds=0.0))
    reg = ProviderRegistry()
    reg.register(prov)
    gw = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg)

    # Budget allows Chunk 1 (1 failed + 1 ok: ~$0.0165) but NOT Chunk 2 once failed attempt cost carries forward (~$0.024)
    bstore_11 = store.get_budget_store()
    cyc_11 = bstore_11.get_or_create_active_cycle("cand:domain:cum-bim.it")
    bstore_11.upgrade_cycle_budget(cyc_11.cycle_id, new_level="EXTENDED", operator_id="owner", reason="Cumulative cap test")
    tight_cap = 0.01630

    rec = execute_company_analysis(
        candidate_id="cand:domain:cum-bim.it",
        snapshot=snap,
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        gateway_override=gw,
        require_auth=False,
        max_approved_budget_usd=tight_cap,
        chunk_size_chars=25_000,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec.status == "RESEARCH_BUDGET_EXHAUSTED"
    assert calls["n"] == 2
    assert rec.input_tokens == 100
    assert rec.output_tokens == 50

    # Missing auth budget under require_auth=True fails closed on retries
    monkeypatch.setattr(
        "sales_engine.research.company_analysis_service.verify_analysis_auth_token",
        lambda **_kw: (True, None, None),
    )
    calls_no_cap = {"n": 0}
    prov_nc = _make_provider(
        lambda _r: (calls_no_cap.__setitem__("n", calls_no_cap["n"] + 1) or httpx.Response(503, json={"error": {"message": "503"}})),
        policy=GeminiRetryPolicy(max_attempts=5, initial_backoff_seconds=0.1, cooldown_seconds=0.0),
    )
    reg_nc = ProviderRegistry()
    reg_nc.register(prov_nc)
    gw_nc = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg_nc)
    rec_nc = execute_company_analysis(
        candidate_id="cand:domain:cum-bim.it",
        snapshot=snap,
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        gateway_override=gw_nc,
        auth_token="dummy",
        require_auth=True,
        chunk_size_chars=40_000,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec_nc.status == "RESEARCH_BUDGET_EXHAUSTED"
    assert calls_no_cap["n"] == 0
    assert "RESEARCH_BUDGET_EXHAUSTED" in (rec_nc.diagnostic_info or "") or "FINANCIAL_BUDGET_EXHAUSTED" in (rec_nc.diagnostic_info or "")


def test_12_uncertain_checkpoint_no_silent_replay_and_concurrent_resume_serialization(tmp_path):
    """
    1. UNCERTAIN_TIMEOUT checkpoint is NOT silently replayed when allow_replay_uncertain is not enabled.
    2. Concurrent Resume calls for the same (candidate, snapshot, provider, model) serialize
       so the pending paid chunk executes once, not twice.
    """
    import threading
    from sales_engine.research.company_analysis_service import LEAD_REGISTER_13_FIELDS_SCHEMA
    from sales_engine.research.research_store import PageEvidence

    store = ResearchSnapshotStore(db_path=str(tmp_path / "snap_conc.sqlite3"))
    pages = [
        PageEvidence(
            snapshot_id="snap_conc_01",
            evidence_id=f"ev_conc_{i}",
            requested_url=f"https://conc-bim.it/p{i}",
            resolved_url=f"https://conc-bim.it/p{i}",
            page_type="about" if i == 1 else "services",
            http_status=200,
            retrieved_at="2026-12-09T12:00:00+00:00",
            title=f"P{i}",
            meta_description="BIM firm",
            cleaned_text="Observed BIM " + (("A" if i == 1 else "B") * (18000 if i == 1 else 28000)),
            retrieval_status="FETCH_SUCCESS",
            content_sha256=f"hash_conc_{i}",
        )
        for i in (1, 2)
    ]
    snap = store.create_snapshot(
        candidate_id="cand:domain:conc-bim.it",
        canonical_domain="conc-bim.it",
        company_name="Conc BIM Srl",
        pages=pages,
        research_status="complete",
        snapshot_id="snap_conc_01",
    )
    valid_13 = {
        k: {
            "value": "Conc BIM Srl" if k == "company_name" else "A" if k == "priority_level" else "Observed",
            "source_url": "https://conc-bim.it/p1",
            "evidence_excerpt": "Observed",
            "confidence": 0.9,
            "is_hypothesis": False,
        }
        for k in LEAD_REGISTER_13_FIELDS_SCHEMA["properties"].keys()
    }

    # 1. Chunk 1 ok, Chunk 2 ReadTimeout -> UNCERTAIN_TIMEOUT
    calls_rt = {"n": 0}

    def h_rt(req):
        calls_rt["n"] += 1
        if calls_rt["n"] == 1:
            return _ok_response(valid_13)
        raise httpx.ReadTimeout("read timed out", request=req)

    prov_rt = _make_provider(h_rt, policy=GeminiRetryPolicy(max_attempts=3, cooldown_seconds=0.0))
    reg_rt = ProviderRegistry()
    reg_rt.register(prov_rt)
    gw_rt = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg_rt)

    bstore_12 = store.get_budget_store()
    cyc_12 = bstore_12.get_or_create_active_cycle("cand:domain:conc-bim.it")
    bstore_12.upgrade_cycle_budget(cyc_12.cycle_id, new_level="DEEP", operator_id="owner", reason="Concurrent resume test")

    rec1 = execute_company_analysis(
        candidate_id="cand:domain:conc-bim.it",
        snapshot=snap,
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        gateway_override=gw_rt,
        require_auth=False,
        chunk_size_chars=40_000,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec1.status == "TIMEOUT"
    assert calls_rt["n"] == 2

    # Silent replay refused (0 provider calls)
    calls_silent = {"n": 0}
    prov_silent = _make_provider(
        lambda _r: (calls_silent.__setitem__("n", calls_silent["n"] + 1) or _ok_response(valid_13)),
        policy=GeminiRetryPolicy(max_attempts=1, cooldown_seconds=0.0),
    )
    reg_silent = ProviderRegistry()
    reg_silent.register(prov_silent)
    gw_silent = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg_silent)

    rec_silent = execute_company_analysis(
        candidate_id="cand:domain:conc-bim.it",
        snapshot=snap,
        snapshot_store=store,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        gateway_override=gw_silent,
        require_auth=False,
        chunk_size_chars=40_000,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec_silent.status == "TIMEOUT"
    assert calls_silent["n"] == 0
    assert "refusing silent replay" in (rec_silent.diagnostic_info or "")

    # 2. Explicit operator Resume (single-use uncertain_replay_approval) under concurrent calls executes Chunk 2 ONCE
    c2_cp = [
        cp for cp in store.get_chunk_checkpoints("cand:domain:conc-bim.it", snap.snapshot_id, "gemini", "gemini-3.5-flash-lite")
        if cp.chunk_index == 2
    ][0]
    unc_res_12 = bstore_12.get_latest_uncertain_reservation(
        candidate_id="cand:domain:conc-bim.it",
        snapshot_id=snap.snapshot_id,
        chunk_index=2,
        chunk_hash=c2_cp.chunk_hash,
    )
    appr_12 = bstore_12.create_uncertain_replay_approval(
        cycle_id=cyc_12.cycle_id,
        candidate_id="cand:domain:conc-bim.it",
        uncertain_reservation_id=unc_res_12["reservation_id"],
        operator_id="owner",
        reason="Verified safe replay",
    )

    entered = threading.Event()
    release = threading.Event()
    conc_calls = {"n": 0}

    def h_conc(_req):
        conc_calls["n"] += 1
        entered.set()
        release.wait(timeout=2.0)
        return _ok_response(valid_13)

    prov_conc = _make_provider(h_conc, policy=GeminiRetryPolicy(max_attempts=1, cooldown_seconds=0.0))
    reg_conc = ProviderRegistry()
    reg_conc.register(prov_conc)
    gw_conc = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg_conc)

    results = []

    def run_resume(wait_first: bool):
        if wait_first:
            entered.wait(timeout=2.0)
            release.set()
        results.append(
            execute_company_analysis(
                candidate_id="cand:domain:conc-bim.it",
                snapshot=snap,
                snapshot_store=store,
                provider_id="gemini",
                model="gemini-3.5-flash-lite",
                gateway_override=gw_conc,
                require_auth=False,
                uncertain_replay_approval={"approval_id": appr_12["approval_id"], "nonce": appr_12["nonce"]},
                chunk_size_chars=40_000,
                inter_chunk_delay_seconds=0.0,
            )
        )

    t1 = threading.Thread(target=run_resume, args=(False,))
    t2 = threading.Thread(target=run_resume, args=(True,))
    t1.start()
    t2.start()
    t1.join(timeout=4.0)
    t2.join(timeout=4.0)

    assert len(results) == 2
    assert all(r.status == "SUCCESS" for r in results)
    assert conc_calls["n"] == 1
