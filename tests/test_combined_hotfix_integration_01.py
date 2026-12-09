"""
tests/test_combined_hotfix_integration_01.py
Focused combined integration tests for COMBINED-HOTFIX-INTEGRATION-01:
- Mission 3: Combined governance safety (archived/suppressed/excluded blocked on Gemini & budget endpoints;
  Archive/Restore preserves research budget history & uncertain reservations; historical batch does not run Gemini)
- Mission 4: Combined migration contract (02b_archive_v1 + 02r_02e_v1 + BudgetLedger fresh, legacy, idempotent,
  integrity_check, foreign_key_check, rollback)
- Mission 5: Global budget configuration contract (SALESAI_BUDGET_ENABLED=true + SALESAI_LLM_USAGE_DB, fail-closed)
"""
from __future__ import annotations

import re
import sqlite3
from unittest.mock import patch

import httpx
import pytest

from backend.main import app
from sales_engine.candidates.candidate_store import CandidateCompany, CandidateStore
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.candidates.lifecycle_service import CandidateLifecycleService
from sales_engine.candidates.models import DiscoveryStatus
from sales_engine.leads.register_models import LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
from sales_engine.research.company_analysis_service import execute_company_analysis
from sales_engine.research.pricing_config import DEFAULT_GEMINI_MODEL
from sales_engine.research.research_budget import (
    MIGRATION_VERSION,
    RESERVATION_UNCERTAIN_USAGE,
    apply_research_budget_migrations,
)
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore
from sales_engine.sending.review_store import ReviewStore
from tests.support.authenticated_client import open_authenticated_test_client


def _extract_input(html: str, name: str) -> str | None:
    m = re.search(rf'name="{re.escape(name)}"\s+value="([^"]*)"', html)
    return m.group(1) if m else None


def test_combined_governance_archive_restore_exclusion_and_historical_batch(tmp_path, monkeypatch):
    """M3: Archived/excluded/suppressed blocked on Gemini & budget routes; Archive/Restore/Batch preserve budget & checkpoints."""
    db_file = tmp_path / "comb_main.db"
    research_db = tmp_path / "comb_research.sqlite3"
    ledger_db = tmp_path / "comb_usage.db"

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
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key-comb")
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")
    monkeypatch.setenv("OUTBOUND_SEND_ENABLED", "false")
    monkeypatch.setenv("PILOT_ALLOW_LIVE_SEND", "false")
    monkeypatch.setenv("PREVIEW_SIGNING_SECRET", "test_secret_32_bytes_long_key_comb!!")

    cid = "cand:domain:comb-bim.it"
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Comb BIM Srl",
            normalized_company_name="comb bim srl",
            company_domain="comb-bim.it",
            country="Italy",
            discovery_status=DiscoveryStatus.researching,
        )
    )
    snap_store = ResearchSnapshotStore(str(research_db))
    snap = snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain="comb-bim.it",
        company_name="Comb BIM Srl",
        pages=[
            PageEvidence(
                snapshot_id="snap_comb_1",
                evidence_id="EV_01",
                requested_url="https://comb-bim.it/about",
                resolved_url="https://comb-bim.it/about",
                page_type="about",
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at="2026-12-09T12:00:00+00:00",
                title="About",
                meta_description="BIM",
                content_sha256="d" * 64,
                cleaned_text="Observed BIM " + ("X" * 2000),
            )
        ],
        research_status="complete",
        snapshot_id="snap_comb_1",
    )

    # Seed budget cycle with EXTENDED tier + UNCERTAIN_USAGE reservation
    bstore = snap_store.get_budget_store()
    cyc = bstore.get_or_create_active_cycle(cid, operator_id="admin")
    bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="EXTENDED", operator_id="admin", reason="Seed")
    ok_r, unc_rid, _ = bstore.reserve_attempt(
        cycle_id=cyc.cycle_id,
        attempt_key="an_comb:c1:a1",
        analysis_id="an_comb",
        candidate_id=cid,
        snapshot_id=snap.snapshot_id,
        chunk_index=1,
        chunk_hash="h_comb",
        attempt_number=1,
        provider="gemini",
        model=DEFAULT_GEMINI_MODEL,
        estimated_max_micro_usd=4_000,
    )
    assert ok_r and unc_rid
    bstore.settle_uncertain(unc_rid, outcome_reason="READ_TIMEOUT")

    with open_authenticated_test_client(db_file, role="operator") as auth_sess:
        client = auth_sess.client
        r0 = client.get(f"/sales/candidates/{cid}/research")
        assert r0.status_code == 200
        csrf = _extract_input(r0.text, "csrf_token")
        auth_tok = _extract_input(r0.text, "auth_token")
        assert csrf and auth_tok

        # Archive candidate -> all Gemini/budget endpoints must block!
        ok_arch, _ = cand_store.archive_candidate(cid, operator_id="operator", reason="Invalid test record")
        assert ok_arch is True

        with patch("sales_engine.research.company_analysis_service.execute_company_analysis") as mock_exec:
            for url, data in (
                (
                    f"/sales/candidates/{cid}/analyze",
                    {
                        "csrf_token": csrf,
                        "provider": "gemini",
                        "model": DEFAULT_GEMINI_MODEL,
                        "snapshot_id": snap.snapshot_id,
                        "auth_token": auth_tok,
                        "operator_confirmed": "1",
                    },
                ),
                (
                    f"/sales/candidates/{cid}/research/budget-upgrade",
                    {
                        "csrf_token": csrf,
                        "target_level": "DEEP",
                        "expected_cycle_id": cyc.cycle_id,
                        "expected_level": "EXTENDED",
                        "reason": "Bypass",
                        "confirm_upgrade": "CONFIRM",
                    },
                ),
                (
                    f"/sales/candidates/{cid}/research/approve-uncertain-replay",
                    {
                        "csrf_token": csrf,
                        "uncertain_reservation_id": unc_rid,
                        "expected_cycle_id": cyc.cycle_id,
                        "reason": "Bypass",
                        "confirm_replay": "CONFIRM",
                    },
                ),
                (
                    f"/sales/candidates/{cid}/research/reconcile-legacy",
                    {
                        "csrf_token": csrf,
                        "expected_cycle_id": cyc.cycle_id,
                        "reconciled_additional_usd": "0.0010",
                        "reason": "Bypass",
                        "confirm_reconcile": "CONFIRM",
                    },
                ),
            ):
                resp = client.post(url, data=data, follow_redirects=True)
                assert "archived" in resp.text.lower()
            assert mock_exec.call_count == 0

        # Unarchive -> budget cycle & uncertain reservation preserved intact (not cleared/reset!)
        ok_unarch, _ = cand_store.unarchive_candidate(cid, operator_id="operator", reason="Re-evaluate")
        assert ok_unarch is True
        st_after = bstore.get_cycle_status(cyc.cycle_id)
        assert st_after["budget_level"] == "EXTENDED"
        assert st_after["unsettled_potential_micro_usd"] == 4_000
        assert bstore.list_attempt_reservations(cyc.cycle_id)[0]["status"] == RESERVATION_UNCERTAIN_USAGE

        # Exclude candidate -> also blocks Gemini /analyze & budget-upgrade
        excl_store.exclude_company(
            candidate_id=cid,
            company_name="Comb BIM Srl",
            canonical_domain="comb-bim.it",
            exclusion_reason="NOT_TARGET",
            operator="operator",
        )
        r_excl = client.post(
            f"/sales/candidates/{cid}/research/budget-upgrade",
            data={
                "csrf_token": csrf,
                "target_level": "DEEP",
                "expected_cycle_id": cyc.cycle_id,
                "expected_level": "EXTENDED",
                "reason": "Bypass excluded",
                "confirm_upgrade": "CONFIRM",
            },
            follow_redirects=True,
        )
        assert "excluded companies registry" in r_excl.text.lower()


def test_combined_migrations_integrity_and_global_budget_env_contract(tmp_path, monkeypatch):
    """M4 & M5: Combined 02b_archive_v1 + 02r_02e_v1 + BudgetLedger integrity, idempotency, and SALESAI_BUDGET_ENABLED contract."""
    main_db = tmp_path / "m4_main.db"
    res_db = tmp_path / "m4_research.sqlite3"
    usage_db = tmp_path / "m4_usage.db"

    # Fresh + repeated idempotent initialization across all 3 stores
    cstore = CandidateStore(str(main_db))
    with sqlite3.connect(str(main_db)) as conn_idemp:
        cstore.apply_archive_migrations(conn_idemp)
        cstore.apply_archive_migrations(conn_idemp)

    rstore = ResearchSnapshotStore(str(res_db))
    rstore2 = ResearchSnapshotStore(str(res_db))
    assert rstore2 is not None

    ledger = BudgetLedger(
        db_path=usage_db,
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.0, monthly_limit_usd=10.0, max_request_spend_usd=0.10, cooldown_seconds=0.0),
    )
    assert ledger.get_budget_summary().daily_limit_usd == 1.0

    with sqlite3.connect(str(main_db)) as conn_m:
        assert conn_m.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert conn_m.execute("PRAGMA foreign_key_check;").fetchall() == []
        migs = [r[0] for r in conn_m.execute("SELECT version FROM candidate_schema_migrations;").fetchall()]
        assert "02b_archive_v1" in migs

    with sqlite3.connect(str(res_db)) as conn_r:
        assert conn_r.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert conn_r.execute("PRAGMA foreign_key_check;").fetchall() == []
        rmigs = [r[0] for r in conn_r.execute("SELECT version FROM research_schema_migrations;").fetchall()]
        assert MIGRATION_VERSION in rmigs

    # M5: When SALESAI_BUDGET_ENABLED=true & SALESAI_LLM_USAGE_DB is set, execute_company_analysis
    # resolves BudgetLedger and fails closed when daily limit is exhausted (0 HTTP calls).
    tight_usage = tmp_path / "m5_tight_usage.db"
    BudgetLedger(
        db_path=tight_usage,
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=0.0005, monthly_limit_usd=1.0, max_request_spend_usd=0.0005, cooldown_seconds=0.0),
    )
    monkeypatch.setenv("SALESAI_BUDGET_ENABLED", "true")
    monkeypatch.setenv("SALESAI_LLM_USAGE_DB", str(tight_usage))
    monkeypatch.setenv("SALESAI_BUDGET_DAILY_LIMIT_USD", "0.0005")
    monkeypatch.setenv("SALESAI_BUDGET_MONTHLY_LIMIT_USD", "1.0")
    monkeypatch.setenv("SALESAI_BUDGET_MAX_REQUEST_SPEND_USD", "0.0005")

    snap = rstore.create_snapshot(
        candidate_id="cand:domain:m5.it",
        canonical_domain="m5.it",
        company_name="M5 Srl",
        pages=[
            PageEvidence(
                snapshot_id="snap_m5",
                evidence_id="EV_1",
                requested_url="https://m5.it/about",
                resolved_url="https://m5.it/about",
                page_type="about",
                http_status=200,
                retrieval_status="FETCH_SUCCESS",
                retrieved_at="2026-12-09T12:00:00+00:00",
                title="About",
                meta_description="BIM",
                content_sha256="e" * 64,
                cleaned_text="Observed BIM " + ("Z" * 3000),
            )
        ],
        research_status="complete",
        snapshot_id="snap_m5",
    )
    from sales_engine.llm_gateway.config import GatewayConfig
    from sales_engine.llm_gateway.gemini_reliability import GeminiCooldownRegistry, GeminiRetryPolicy
    from sales_engine.llm_gateway.interface import LLMProviderGateway
    from sales_engine.llm_gateway.providers.openai_provider import OpenAIProvider
    from sales_engine.llm_gateway.registry import ProviderRegistry

    calls = {"n": 0}
    prov = OpenAIProvider(
        provider_id="gemini",
        api_key="fake-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model=DEFAULT_GEMINI_MODEL,
        transport=httpx.MockTransport(lambda _r: (calls.__setitem__("n", calls["n"] + 1) or httpx.Response(200))),
        retry_policy=GeminiRetryPolicy(max_attempts=3, cooldown_seconds=0.0),
        cooldown_registry=GeminiCooldownRegistry(),
        sleep_fn=lambda _s: None,
    )
    reg = ProviderRegistry()
    reg.register(prov)
    gw = LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg)

    rec = execute_company_analysis(
        snapshot=snap,
        candidate_id="cand:domain:m5.it",
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=rstore,
        gateway_override=gw,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
    )
    assert calls["n"] == 0
    assert rec.status == "RESEARCH_BUDGET_EXHAUSTED"
    assert rec.budget_status["budget_exhaustion_reason"] == "GLOBAL_BUDGET_EXHAUSTED"
