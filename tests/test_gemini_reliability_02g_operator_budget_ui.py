"""
tests/test_gemini_reliability_02g_operator_budget_ui.py
Authenticated FastAPI TestClient QA for PHASE-02R-02G:
- Read-only GET budget panel (no cycles/nonces/migrations/HTTP calls)
- Adaptive budget upgrades ($0.010 -> $0.025 -> $0.050 max), stale/cross-candidate/invalid rejection
- Global BudgetLedger + ResearchBudgetStore linked per-attempt reservations (valid retries + global cap exhaustion)
- Analyze / Resume controls, uncertain attempt review, explicit single-use replay approval, fresh auth cannot replay
- Legacy exposure review & auditable reconciliation (no arbitrary zero-cost text bypass)
- Cooldown UI display without auto-execution
- CSRF & authentication enforcement, approved field & finalization preservation
"""
from __future__ import annotations

import json
import re
import sqlite3
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.main import app
from sales_engine.candidates.candidate_store import CandidateCompany, CandidateStore
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.candidates.models import DiscoveryStatus
from sales_engine.leads.register_models import LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig, ReservationStatus
from sales_engine.llm_gateway.config import GatewayConfig
from sales_engine.llm_gateway.gemini_reliability import (
    GLOBAL_GEMINI_COOLDOWN,
    GeminiCooldownRegistry,
    GeminiRetryPolicy,
    build_cooldown_scope_key,
)
from sales_engine.llm_gateway.interface import LLMProviderGateway
from sales_engine.llm_gateway.providers.openai_provider import OpenAIProvider
from sales_engine.llm_gateway.registry import ProviderRegistry
from sales_engine.research.company_analysis_service import (
    LEAD_REGISTER_13_FIELDS_SCHEMA,
    execute_company_analysis,
)
from sales_engine.research.pricing_config import DEFAULT_GEMINI_MODEL
from sales_engine.research.research_budget import (
    RESERVATION_CONFIRMED,
    RESERVATION_UNCERTAIN_USAGE,
    ResearchBudgetStore,
)
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore
from sales_engine.sending.review_store import ReviewStore
from tests.support.authenticated_client import open_authenticated_test_client


@pytest.fixture(autouse=True)
def _clean_cooldown():
    GLOBAL_GEMINI_COOLDOWN.clear()
    yield
    GLOBAL_GEMINI_COOLDOWN.clear()


def _valid_13(name: str = "Gamma BIM Srl", url: str = "https://gamma-bim.it/about") -> dict:
    return {
        k: {
            "value": name if k == "company_name" else "A" if k == "priority_level" else "Observed",
            "source_url": url,
            "evidence_excerpt": "Observed",
            "confidence": 0.9,
            "is_hypothesis": False,
        }
        for k in LEAD_REGISTER_13_FIELDS_SCHEMA["properties"].keys()
    }


def _ok_resp(content_obj=None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-02g",
            "model": DEFAULT_GEMINI_MODEL,
            "choices": [
                {
                    "message": {"role": "assistant", "content": json.dumps(content_obj or _valid_13())},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 200, "completion_tokens": 100},
        },
    )


def _extract_input(html: str, name: str) -> str | None:
    m = re.search(rf'name="{re.escape(name)}"\s+value="([^"]*)"', html)
    return m.group(1) if m else None


@pytest.fixture
def ui_env(tmp_path, monkeypatch):
    db_file = tmp_path / "ui02g_main.db"
    research_db = tmp_path / "ui02g_research.sqlite3"
    ledger_db = tmp_path / "ui02g_llm_usage.db"

    cand_store = CandidateStore(str(db_file))
    ReviewStore(str(db_file))
    reg_store = LeadRegisterStore(str(db_file))
    reg_store._init_db()
    excl_store = ExcludedCompaniesStore(str(db_file))
    excl_store._init_db()

    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_file))
    monkeypatch.setenv("SALESAI_DB_PATH", str(db_file))
    monkeypatch.setenv("SALESAI_CANDIDATES_DB", str(db_file))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(research_db))
    monkeypatch.setenv("SALESAI_LLM_USAGE_DB", str(ledger_db))
    monkeypatch.setenv("SALESAI_BUDGET_ENABLED", "false")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key-ui-02g")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    monkeypatch.setenv("PREVIEW_SIGNING_SECRET", "test_secret_32_bytes_long_key_02g!!")

    cid1 = "cand:domain:gamma-bim.it"
    cid2 = "cand:domain:other-bim.it"
    for cid, dom, cname in (
        (cid1, "gamma-bim.it", "Gamma BIM Srl"),
        (cid2, "other-bim.it", "Other BIM Srl"),
    ):
        cand_store.save_candidate(
            CandidateCompany(
                candidate_id=cid,
                company_name=cname,
                normalized_company_name=cname.lower(),
                company_domain=dom,
                country="Italy",
                discovery_status=DiscoveryStatus.researching,
            )
        )

    snap_store = ResearchSnapshotStore(str(research_db))
    snap = snap_store.create_snapshot(
        candidate_id=cid1,
        canonical_domain="gamma-bim.it",
        company_name="Gamma BIM Srl",
        pages=[
            PageEvidence(
                snapshot_id="snap_02g_1",
                evidence_id="EV_01",
                requested_url="https://gamma-bim.it/about",
                resolved_url="https://gamma-bim.it/about",
                page_type="about",
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at="2026-12-09T12:00:00+00:00",
                title="About Gamma BIM",
                meta_description="BIM engineering",
                content_sha256="b" * 64,
                cleaned_text="Observed Gamma BIM Srl Revit MEP engineering " + ("X" * 3000),
            )
        ],
        research_status="complete",
        snapshot_id="snap_02g_1",
    )

    # Seed an approved Lead Register field to verify preservation across budget/analysis ops
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid1,
            company_name="Gamma BIM Srl (Operator Approved)",
            official_website="https://gamma-bim.it",
            business_activities="BIM & MEP Engineering",
            verification_status="PARTIAL",
        )
    )

    return {
        "db_file": db_file,
        "research_db": research_db,
        "ledger_db": ledger_db,
        "snap_store": snap_store,
        "snap": snap,
        "reg_store": reg_store,
        "cid1": cid1,
        "cid2": cid2,
    }


def test_01_readonly_get_and_budget_upgrade_ui_with_csrf_and_auth(ui_env):
    """GET displays STANDARD without mutating DB; upgrades to EXTENDED/DEEP work; invalid/stale/CSRF/unauth blocked."""
    cid1 = ui_env["cid1"]
    cid2 = ui_env["cid2"]
    research_db = ui_env["research_db"]

    with open_authenticated_test_client(ui_env["db_file"], role="operator") as auth_sess:
        client = auth_sess.client
        # Unauthenticated request (no session cookie) rejected/redirected
        unauth = TestClient(app)
        r_unauth = unauth.post(
            f"/sales/candidates/{cid1}/research/budget-upgrade",
            data={"target_level": "EXTENDED", "reason": "x", "confirm_upgrade": "CONFIRM"},
            follow_redirects=False,
        )
        assert r_unauth.status_code in (302, 303, 401, 403)
        # 1. Read-only GET must NOT create any cycle or consume nonces
        r_get = client.get(f"/sales/candidates/{cid1}/research")
        assert r_get.status_code == 200
        html = r_get.text
        assert "Durable Research Budget" in html
        assert "Tier: STANDARD ($0.010 Ceiling)" in html
        assert "Confirmed API Cost" in html
        assert "Reserved / Uncertain Exposure (Not Confirmed)" in html
        assert "Available Budget" in html
        assert "Estimated Next-Attempt Cost" in html
        assert "Increase Budget to $0.025" in html
        assert "Increase Budget to $0.050" in html

        with sqlite3.connect(str(research_db)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM research_budget_cycles;").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM consumed_auth_nonces;").fetchone()[0] == 0

        csrf = _extract_input(html, "csrf_token")
        assert csrf

        # 2. Missing CSRF rejected
        r_nocsrf = client.post(
            f"/sales/candidates/{cid1}/research/budget-upgrade",
            data={"target_level": "EXTENDED", "reason": "No CSRF", "confirm_upgrade": "CONFIRM"},
            follow_redirects=False,
        )
        assert r_nocsrf.status_code == 403

        # 3. Arbitrary / above-max tier rejected
        r_bad = client.post(
            f"/sales/candidates/{cid1}/research/budget-upgrade",
            data={"csrf_token": csrf, "target_level": "UNLIMITED", "reason": "Bad", "confirm_upgrade": "CONFIRM"},
            follow_redirects=True,
        )
        assert "only approved tiers EXTENDED" in r_bad.text

        # 4. Valid upgrade STANDARD -> EXTENDED ($0.025) with zero HTTP provider calls
        with patch("sales_engine.research.company_analysis_service.execute_company_analysis") as mock_exec:
            r_ext = client.post(
                f"/sales/candidates/{cid1}/research/budget-upgrade",
                data={
                    "csrf_token": csrf,
                    "target_level": "EXTENDED",
                    "expected_cycle_id": "",
                    "expected_level": "STANDARD",
                    "reason": "Need full site coverage",
                    "confirm_upgrade": "CONFIRM",
                },
                follow_redirects=True,
            )
            assert mock_exec.call_count == 0
        assert r_ext.status_code == 200
        assert "Tier: EXTENDED ($0.025 Ceiling)" in r_ext.text
        assert "No provider request was dispatched" in r_ext.text
        cyc_id = _extract_input(r_ext.text, "expected_cycle_id")
        assert cyc_id and cyc_id.startswith("cyc_")

        # 5. Stale expected_level rejected (STANDARD when already EXTENDED)
        r_stale = client.post(
            f"/sales/candidates/{cid1}/research/budget-upgrade",
            data={
                "csrf_token": csrf,
                "target_level": "EXTENDED",
                "expected_cycle_id": cyc_id,
                "expected_level": "STANDARD",
                "reason": "Duplicate click",
                "confirm_upgrade": "CONFIRM",
            },
            follow_redirects=True,
        )
        assert "stale budget tier" in r_stale.text.lower()

        # 6. Cross-candidate cycle_id rejected
        r_cross = client.post(
            f"/sales/candidates/{cid2}/research/budget-upgrade",
            data={
                "csrf_token": csrf,
                "target_level": "EXTENDED",
                "expected_cycle_id": cyc_id,
                "expected_level": "STANDARD",
                "reason": "Cross candidate",
                "confirm_upgrade": "CONFIRM",
            },
            follow_redirects=True,
        )
        assert "stale or mismatched research cycle" in r_cross.text.lower()

        # 7. Valid upgrade EXTENDED -> DEEP ($0.050 max)
        r_deep = client.post(
            f"/sales/candidates/{cid1}/research/budget-upgrade",
            data={
                "csrf_token": csrf,
                "target_level": "DEEP",
                "expected_cycle_id": cyc_id,
                "expected_level": "EXTENDED",
                "reason": "Max approved tier",
                "confirm_upgrade": "CONFIRM",
            },
            follow_redirects=True,
        )
        assert "Tier: DEEP ($0.050 Ceiling)" in r_deep.text
        assert "Maximum authorized cumulative research ceiling ($0.050 / DEEP) reached" in r_deep.text


def test_02_global_ledger_linked_retries_and_global_exhaustion(ui_env, monkeypatch):
    """M1/M8: Linked global BudgetLedger + ResearchBudgetStore permits valid separately reserved retries and enforces stricter global cap."""
    cid1 = ui_env["cid1"]
    snap_store = ui_env["snap_store"]
    snap = ui_env["snap"]
    ledger_db = ui_env["ledger_db"]

    # 1. Valid separately reserved retries (503 on attempt 1 -> 200 on attempt 2) succeed under BOTH stores
    ledger_ok = BudgetLedger(
        db_path=ledger_db,
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.0, monthly_limit_usd=10.0, max_request_spend_usd=0.10, cooldown_seconds=0.0),
    )
    calls = {"n": 0}

    def h_retry(_r):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": {"message": "Overloaded"}})
        return _ok_resp()

    prov = OpenAIProvider(
        provider_id="gemini",
        api_key="fake-gemini-key-ui-02g",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model=DEFAULT_GEMINI_MODEL,
        transport=httpx.MockTransport(h_retry),
        retry_policy=GeminiRetryPolicy(max_attempts=5, initial_backoff_seconds=0.01, cooldown_seconds=0.0),
        cooldown_registry=GeminiCooldownRegistry(),
        sleep_fn=lambda _s: None,
        rng_fn=lambda _a, _b: 0.0,
    )
    reg = ProviderRegistry()
    reg.register(prov)
    gw = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg)

    bstore_ok = snap_store.get_budget_store()
    cyc_ok = bstore_ok.get_or_create_active_cycle(cid1)
    bstore_ok.upgrade_cycle_budget(cyc_ok.cycle_id, new_level="EXTENDED", operator_id="owner", reason="Allow 503 retry")

    rec = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid1,
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=snap_store,
        gateway_override=gw,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
        global_budget_ledger=ledger_ok,
    )
    assert rec.status == "SUCCESS"
    assert calls["n"] == 2
    bstore = snap_store.get_budget_store()
    res_rows = bstore.list_attempt_reservations(rec.cycle_id)
    assert len(res_rows) == 2
    assert res_rows[0]["status"] == RESERVATION_UNCERTAIN_USAGE
    assert res_rows[1]["status"] == RESERVATION_CONFIRMED
    assert res_rows[0]["global_reservation_id"] is not None
    assert res_rows[1]["global_reservation_id"] is not None
    assert res_rows[0]["global_reservation_id"] != res_rows[1]["global_reservation_id"]
    gs = ledger_ok.get_budget_summary()
    assert gs.status_counts_today.get(ReservationStatus.UNCERTAIN.value, 0) == 1
    assert gs.status_counts_today.get(ReservationStatus.RECONCILED.value, 0) == 1

    # 2. Stricter global limit blocks dispatch BEFORE ResearchBudgetStore reserves or HTTP fires
    ledger_tight = BudgetLedger(
        db_path=ui_env["db_file"].parent / "tight_global.db",
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=0.0005, monthly_limit_usd=1.0, max_request_spend_usd=0.0005, cooldown_seconds=0.0),
    )
    calls_t = {"n": 0}
    prov_t = OpenAIProvider(
        provider_id="gemini",
        api_key="fake-gemini-key-ui-02g",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model=DEFAULT_GEMINI_MODEL,
        transport=httpx.MockTransport(lambda _r: (calls_t.__setitem__("n", calls_t["n"] + 1) or _ok_resp())),
        retry_policy=GeminiRetryPolicy(max_attempts=3, initial_backoff_seconds=0.01, cooldown_seconds=0.0),
        cooldown_registry=GeminiCooldownRegistry(),
        sleep_fn=lambda _s: None,
    )
    reg_t = ProviderRegistry()
    reg_t.register(prov_t)
    gw_t = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg_t)
    snap2 = snap_store.create_snapshot(
        candidate_id=ui_env["cid2"],
        canonical_domain="other-bim.it",
        company_name="Other BIM Srl",
        pages=[
            PageEvidence(
                snapshot_id="snap_02g_2",
                evidence_id="EV_02",
                requested_url="https://other-bim.it/about",
                resolved_url="https://other-bim.it/about",
                page_type="about",
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at="2026-12-09T12:00:00+00:00",
                title="About",
                meta_description="BIM",
                content_sha256="c" * 64,
                cleaned_text="Observed BIM " + ("Y" * 3000),
            )
        ],
        research_status="complete",
        snapshot_id="snap_02g_2",
    )
    rec_t = execute_company_analysis(
        snapshot=snap2,
        candidate_id=ui_env["cid2"],
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=snap_store,
        gateway_override=gw_t,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
        global_budget_ledger=ledger_tight,
    )
    assert calls_t["n"] == 0
    assert rec_t.status == "RESEARCH_BUDGET_EXHAUSTED"
    assert rec_t.budget_status["budget_exhaustion_reason"] == "GLOBAL_BUDGET_EXHAUSTED"
    assert len(bstore.list_attempt_reservations(rec_t.cycle_id)) == 0


def test_03_uncertain_replay_ui_and_cooldown_ui_and_approved_field_preservation(ui_env):
    """Uncertain attempt review, explicit single-use replay approval, fresh auth cannot replay, cooldown display."""
    cid1 = ui_env["cid1"]
    snap_store = ui_env["snap_store"]
    snap = ui_env["snap"]
    bstore = snap_store.get_budget_store()
    cyc = bstore.get_or_create_active_cycle(cid1, operator_id="admin")
    bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="EXTENDED", operator_id="admin", reason="Room for replay")

    # Seed an UNCERTAIN_USAGE reservation via ReadTimeout
    def h_rt(req):
        raise httpx.ReadTimeout("timeout", request=req)

    prov_rt = OpenAIProvider(
        provider_id="gemini",
        api_key="fake-gemini-key-ui-02g",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model=DEFAULT_GEMINI_MODEL,
        transport=httpx.MockTransport(h_rt),
        retry_policy=GeminiRetryPolicy(max_attempts=3, cooldown_seconds=0.0),
        cooldown_registry=GeminiCooldownRegistry(),
        sleep_fn=lambda _s: None,
    )
    reg_rt = ProviderRegistry()
    reg_rt.register(prov_rt)
    gw_rt = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg_rt)
    rec_to = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid1,
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=snap_store,
        gateway_override=gw_rt,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec_to.status == "TIMEOUT"
    unc_res_id = bstore.list_attempt_reservations(cyc.cycle_id)[0]["reservation_id"]

    with open_authenticated_test_client(ui_env["db_file"], role="operator") as auth_sess:
        client = auth_sess.client
        # 1. GET displays Review Uncertain Attempt panel & disables Analyze button
        r1 = client.get(f"/sales/candidates/{cid1}/research")
        assert r1.status_code == 200
        assert "Review Uncertain Attempt" in r1.text
        assert unc_res_id in r1.text
        assert "Blocked: Uncertain Replay Approval Required" in r1.text
        csrf = _extract_input(r1.text, "csrf_token")
        auth_tok = _extract_input(r1.text, "auth_token")
        assert csrf and auth_tok

        # 2. Fresh auth_token ALONE on POST /analyze CANNOT replay (0 HTTP calls)
        calls_replay = {"n": 0}
        prov_ok = OpenAIProvider(
            provider_id="gemini",
            api_key="fake-gemini-key-ui-02g",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            allowed_hosts={"generativelanguage.googleapis.com"},
            default_model=DEFAULT_GEMINI_MODEL,
            transport=httpx.MockTransport(lambda _r: (calls_replay.__setitem__("n", calls_replay["n"] + 1) or _ok_resp())),
            retry_policy=GeminiRetryPolicy(max_attempts=3, cooldown_seconds=0.0),
            cooldown_registry=GeminiCooldownRegistry(),
            sleep_fn=lambda _s: None,
        )
        reg_ok = ProviderRegistry()
        reg_ok.register(prov_ok)
        gw_ok = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg_ok)

        with patch("sales_engine.research.company_analysis_service.build_analysis_gateway", return_value=(gw_ok, DEFAULT_GEMINI_MODEL)):
            r_blk = client.post(
                f"/sales/candidates/{cid1}/analyze",
                data={
                    "csrf_token": csrf,
                    "provider": "gemini",
                    "model": DEFAULT_GEMINI_MODEL,
                    "snapshot_id": snap.snapshot_id,
                    "auth_token": auth_tok,
                    "operator_confirmed": "1",
                },
                follow_redirects=True,
            )
        assert calls_replay["n"] == 0
        assert "refusing silent replay" in r_blk.text.lower()

        # 3. Authorize Uncertain Replay creates single-use approval WITHOUT dispatching Gemini
        r_appr = client.post(
            f"/sales/candidates/{cid1}/research/approve-uncertain-replay",
            data={
                "csrf_token": csrf,
                "uncertain_reservation_id": unc_res_id,
                "expected_cycle_id": cyc.cycle_id,
                "reason": "Verified no upstream charge",
                "confirm_replay": "CONFIRM",
            },
            follow_redirects=True,
        )
        assert calls_replay["n"] == 0
        assert "Active Single-Use Replay Approval Ready" in r_appr.text
        appr_id = _extract_input(r_appr.text, "replay_approval_id")
        appr_nonce = _extract_input(r_appr.text, "replay_approval_nonce")
        auth_tok2 = _extract_input(r_appr.text, "auth_token")
        assert appr_id and appr_nonce and auth_tok2

        # 4. Now POST /analyze with bound approval executes replay ONCE and preserves original uncertain attempt
        with patch("sales_engine.research.company_analysis_service.build_analysis_gateway", return_value=(gw_ok, DEFAULT_GEMINI_MODEL)):
            r_ok = client.post(
                f"/sales/candidates/{cid1}/analyze",
                data={
                    "csrf_token": csrf,
                    "provider": "gemini",
                    "model": DEFAULT_GEMINI_MODEL,
                    "snapshot_id": snap.snapshot_id,
                    "auth_token": auth_tok2,
                    "operator_confirmed": "1",
                    "replay_approval_id": appr_id,
                    "replay_approval_nonce": appr_nonce,
                },
                follow_redirects=True,
            )
        assert calls_replay["n"] == 1
        assert "LLM analysis completed successfully" in r_ok.text
        all_res = bstore.list_attempt_reservations(cyc.cycle_id)
        assert len(all_res) == 2
        assert all_res[0]["status"] == RESERVATION_UNCERTAIN_USAGE
        assert all_res[1]["status"] == RESERVATION_CONFIRMED

        # 5. Approved Lead Register field preserved untouched
        reg_after = ui_env["reg_store"].get_record(cid1)
        assert reg_after.company_name == "Gamma BIM Srl (Operator Approved)"

        # 6. Cooldown display on GET without auto-execution
        scope = build_cooldown_scope_key("gemini", DEFAULT_GEMINI_MODEL, "fake-gemini-key-ui-02g")
        GLOBAL_GEMINI_COOLDOWN.record_cooldown(scope, 60.0, "TRANSIENT_PROVIDER_UNAVAILABLE")
        r_cd = client.get(f"/sales/candidates/{cid1}/research")
        assert r_cd.status_code == 200
        assert "Gemini Cooldown Active" in r_cd.text
        assert "No automatic request will fire when cooldown expires" in r_cd.text
        assert calls_replay["n"] == 1


def test_04_legacy_exposure_review_ui_and_safeguards(ui_env):
    """Legacy unbounded exposure displays exact historical record, rejects arbitrary $0 text, and reconciles cleanly."""
    cid2 = ui_env["cid2"]
    research_db = ui_env["research_db"]

    with sqlite3.connect(str(research_db)) as conn:
        conn.execute(
            """
            INSERT INTO research_snapshots VALUES (
                'snap_leg_02g', ?, 'other-bim.it', 'Other BIM Srl',
                '2026-01-01', '2026-01-01', '2.0', '2.0', '1.0', 'complete', 1, 1, 'chk_leg', ''
            );
            """,
            (cid2,),
        )
        conn.execute(
            """
            INSERT INTO analysis_chunk_attempts VALUES (
                'att_leg_02g', 'cr_leg', 'an_leg', ?, 'snap_leg_02g', 'chk_leg',
                1, 1, 'h_leg', 'gemini', 'gemini-3.5-flash-lite', '2.1.0', '2.1.0',
                'UNCERTAIN_TIMEOUT', '2026-01-01', NULL, NULL, NULL, NULL, NULL, '{}', 'legacy timeout'
            );
            """,
            (cid2,),
        )
        conn.commit()

    with open_authenticated_test_client(ui_env["db_file"], role="operator") as auth_sess:
        client = auth_sess.client
        r_get = client.get(f"/sales/candidates/{cid2}/research")
        assert r_get.status_code == 200
        assert "LEGACY_UNBOUNDED_EXPOSURE" in r_get.text
        assert "att_leg_02g" in r_get.text
        csrf = _extract_input(r_get.text, "csrf_token")
        assert csrf

        # Arbitrary text as evidence_ref for $0 MUST be rejected!
        r_arb = client.post(
            f"/sales/candidates/{cid2}/research/reconcile-legacy",
            data={
                "csrf_token": csrf,
                "expected_cycle_id": "",
                "reconciled_additional_usd": "0",
                "evidence_ref": "looks fine to me",
                "reason": "Want to clear",
                "confirm_reconcile": "CONFIRM",
            },
            follow_redirects=True,
        )
        assert "Arbitrary zero-cost legacy settlement is prohibited" in r_arb.text
        assert "LEGACY_UNBOUNDED_EXPOSURE" in r_arb.text

        # Positive conservative bound reconciles cleanly and unblocks
        r_ok = client.post(
            f"/sales/candidates/{cid2}/research/reconcile-legacy",
            data={
                "csrf_token": csrf,
                "expected_cycle_id": "",
                "reconciled_additional_usd": "0.0040",
                "evidence_ref": "",
                "reason": "Conservative upper bound for legacy timeout",
                "confirm_reconcile": "CONFIRM",
            },
            follow_redirects=True,
        )
        assert "Legacy exposure reconciled" in r_ok.text
        assert "LEGACY_UNBOUNDED_EXPOSURE" not in r_ok.text
        assert "$0.004000" in r_ok.text
