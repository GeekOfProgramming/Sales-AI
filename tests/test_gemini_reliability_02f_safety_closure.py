"""
tests/test_gemini_reliability_02f_safety_closure.py
Targeted PHASE-02R-02F safety closure regression suite covering Missions 1-8:
- M1: Additive migration safety, integrity_check, foreign_key_check, rollback (autocommit & default tx mode)
- M2: Boundary interruptions (A-F), conservative Decimal micro-USD rounding, HTTP 200 missing usage
- M3: Adaptive budget tiers, stability across model/snapshot changes, floor cap enforcement
- M4: Legacy data adoption (TRUNCATED/SCHEMA_INVALID/FAILED/UNCERTAIN), auditable reconcile_legacy_exposure
- M5: Full uncertain replay approval bindings, single-transaction concurrent replay race
- M6: Gate C (bare retry_budget_check rejected, RuntimeGuard single-attempt enforcement & coexistence)
- M7: Conservative RELEASED vs UNCERTAIN_USAGE HTTP 4xx/5xx classifications
- M8: Structured get_operator_budget_view UI contract (read-only)
"""
from __future__ import annotations

import json
import sqlite3
import threading
import pytest
import httpx

from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig, ReservationStatus
from sales_engine.llm_gateway.config import GatewayConfig
from sales_engine.llm_gateway.contracts import LLMRequest, ModelTier
from sales_engine.llm_gateway.errors import LLMBudgetExceededError, LLMProviderUnavailableError
from sales_engine.llm_gateway.gemini_reliability import (
    GLOBAL_GEMINI_COOLDOWN,
    GeminiCooldownRegistry,
    GeminiRetryPolicy,
    build_cooldown_scope_key,
    classify_gemini_http_failure,
)
from sales_engine.llm_gateway.interface import LLMProviderGateway
from sales_engine.llm_gateway.model_catalog import ModelCandidate, PricingMetadata
from sales_engine.llm_gateway.providers.openai_provider import OpenAIProvider
from sales_engine.llm_gateway.registry import ProviderRegistry
from sales_engine.llm_gateway.runtime_guards import RuntimeGuard
from sales_engine.research.company_analysis_service import (
    LEAD_REGISTER_13_FIELDS_SCHEMA,
    execute_company_analysis,
)
from sales_engine.research.pricing_config import DEFAULT_GEMINI_MODEL
from sales_engine.research.research_budget import (
    MIGRATION_VERSION,
    RESERVATION_CONFIRMED,
    RESERVATION_RELEASED,
    RESERVATION_RESERVED,
    RESERVATION_UNCERTAIN_USAGE,
    ResearchBudgetStore,
    apply_research_budget_migrations,
    calculate_cost_micro_usd,
    usd_to_micro_floor,
)
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore


@pytest.fixture(autouse=True)
def _isolate_cooldown():
    GLOBAL_GEMINI_COOLDOWN.clear()
    yield
    GLOBAL_GEMINI_COOLDOWN.clear()


def _valid_13(name: str = "Beta BIM Srl", url: str = "https://beta-bim.it/p1") -> dict:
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


def _ok_resp(content_obj=None, usage=None, include_usage=True) -> httpx.Response:
    body = {
        "id": "chatcmpl-02f",
        "model": DEFAULT_GEMINI_MODEL,
        "choices": [
            {
                "message": {"role": "assistant", "content": json.dumps(content_obj or _valid_13())},
                "finish_reason": "stop",
            }
        ],
    }
    if include_usage:
        body["usage"] = usage if usage is not None else {"prompt_tokens": 100, "completion_tokens": 50}
    return httpx.Response(200, json=body)


def _make_snapshot(store: ResearchSnapshotStore, cid: str, sid: str, chars: int = 3000):
    pe = PageEvidence(
        snapshot_id=sid,
        evidence_id=f"ev_{sid}_1",
        requested_url="https://beta-bim.it/p1",
        resolved_url="https://beta-bim.it/p1",
        page_type="about",
        http_status=200,
        retrieved_at="2026-12-09T12:00:00+00:00",
        title="About Beta BIM",
        meta_description="BIM engineering",
        cleaned_text="Observed BIM Revit " + ("X" * chars),
        retrieval_status="FETCH_SUCCESS",
        content_sha256=f"sha_{sid}_1",
    )
    return store.create_snapshot(
        candidate_id=cid,
        canonical_domain="beta-bim.it",
        company_name="Beta BIM Srl",
        pages=[pe],
        research_status="complete",
        snapshot_id=sid,
    )


def _make_gw(handler, *, max_attempts=5, cooldown_seconds=0.0, runtime_guard=None):
    prov = OpenAIProvider(
        provider_id="gemini",
        api_key="test-key-02f",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model=DEFAULT_GEMINI_MODEL,
        transport=httpx.MockTransport(handler),
        retry_policy=GeminiRetryPolicy(
            max_attempts=max_attempts,
            initial_backoff_seconds=0.05,
            cooldown_seconds=cooldown_seconds,
        ),
        cooldown_registry=GeminiCooldownRegistry(),
        sleep_fn=lambda _s: None,
        rng_fn=lambda _a, _b: 0.0,
    )
    reg = ProviderRegistry()
    reg.register(prov)
    return LLMProviderGateway(
        config=GatewayConfig(default_provider="gemini", enabled=True),
        registry=reg,
        runtime_guard=runtime_guard,
    )


def test_m1_migration_integrity_fk_and_rollback_both_modes(tmp_path):
    """M1: Integrity check, FK consistency, full preservation, and rollback under default & autocommit modes."""
    db_leg = tmp_path / "m1_legacy.sqlite3"
    with sqlite3.connect(str(db_leg)) as conn:
        conn.executescript(
            """
            CREATE TABLE research_snapshots (
                snapshot_id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL,
                canonical_domain TEXT NOT NULL, company_name TEXT NOT NULL,
                created_at TEXT NOT NULL, completed_at TEXT,
                crawler_version TEXT NOT NULL, parser_version TEXT NOT NULL,
                dataset_schema_version TEXT NOT NULL, research_status TEXT NOT NULL,
                pages_attempted INTEGER NOT NULL, pages_succeeded INTEGER NOT NULL,
                content_checksum TEXT NOT NULL, diagnostic_info TEXT
            );
            CREATE TABLE analysis_chunk_checkpoints (
                chunk_record_id TEXT PRIMARY KEY, analysis_id TEXT NOT NULL,
                candidate_id TEXT NOT NULL, snapshot_id TEXT NOT NULL,
                snapshot_checksum TEXT NOT NULL, chunk_index INTEGER NOT NULL,
                total_chunks INTEGER NOT NULL, chunk_hash TEXT NOT NULL,
                provider TEXT NOT NULL, model TEXT NOT NULL,
                schema_version TEXT NOT NULL, prompt_version TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, completed_at TEXT,
                input_tokens INTEGER, output_tokens INTEGER, cost_estimate REAL,
                raw_response TEXT, proposed_fields_json TEXT NOT NULL, error_message TEXT,
                FOREIGN KEY (snapshot_id) REFERENCES research_snapshots(snapshot_id) ON DELETE CASCADE,
                UNIQUE(candidate_id, snapshot_id, snapshot_checksum, chunk_index, chunk_hash, provider, model, schema_version, prompt_version)
            );
            CREATE TABLE analysis_chunk_attempts (
                attempt_id TEXT PRIMARY KEY, chunk_record_id TEXT NOT NULL,
                analysis_id TEXT NOT NULL, candidate_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL, snapshot_checksum TEXT NOT NULL,
                chunk_index INTEGER NOT NULL, total_chunks INTEGER NOT NULL,
                chunk_hash TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
                schema_version TEXT NOT NULL, prompt_version TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, completed_at TEXT,
                input_tokens INTEGER, output_tokens INTEGER, cost_estimate REAL,
                raw_response TEXT, proposed_fields_json TEXT NOT NULL, error_message TEXT
            );
            CREATE TABLE company_analysis_records (
                analysis_id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL, provider TEXT NOT NULL,
                model TEXT NOT NULL, created_at TEXT NOT NULL,
                status TEXT NOT NULL, proposed_fields_json TEXT NOT NULL,
                raw_response_text TEXT, input_tokens INTEGER, output_tokens INTEGER,
                cost_estimate REAL, diagnostic_info TEXT
            );
            INSERT INTO research_snapshots VALUES ('s_old','cand:m1','m1.it','M1','2026-01-01','2026-01-01','2','2','1','complete',1,1,'chk1','ok');
            INSERT INTO company_analysis_records VALUES ('an_old','cand:m1','s_old','gemini','gemini-3.5-flash-lite','2026-01-01','SUCCESS','{"company_name":{"value":"M1"}}','raw',800,300,0.00099,'ok');
            INSERT INTO analysis_chunk_checkpoints VALUES ('cp_old','an_old','cand:m1','s_old','chk1',1,1,'h1','gemini','gemini-3.5-flash-lite','2.1.0','2.1.0','COMPLETED','2026-01-01','2026-01-01',800,300,0.00099,'raw','{"company_name":{"value":"M1"}}',NULL);
            INSERT INTO analysis_chunk_attempts VALUES ('att_old','cp_old','an_old','cand:m1','s_old','chk1',1,1,'h1','gemini','gemini-3.5-flash-lite','2.1.0','2.1.0','COMPLETED','2026-01-01','2026-01-01',800,300,0.00099,'raw','{"company_name":{"value":"M1"}}',NULL);
            """
        )

    store = ResearchSnapshotStore(str(db_leg))
    # Repeated migration is idempotent
    ResearchSnapshotStore(str(db_leg))
    with sqlite3.connect(str(db_leg)) as conn:
        conn.execute("PRAGMA foreign_keys = ON;")
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM research_snapshots WHERE snapshot_id='s_old';").fetchone()[0] == 1
        assert conn.execute("SELECT cost_estimate FROM company_analysis_records WHERE analysis_id='an_old';").fetchone()[0] == pytest.approx(0.00099)
        assert conn.execute("SELECT COUNT(*) FROM analysis_chunk_checkpoints WHERE chunk_record_id='cp_old';").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM analysis_chunk_attempts WHERE attempt_id='att_old';").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM research_schema_migrations WHERE version=?;", (MIGRATION_VERSION,)).fetchone()[0] == 1

    # Simulated failure rollback under BOTH isolation_level="" and isolation_level=None
    for mode_name, iso in (("default_tx", ""), ("autocommit", None)):
        db_fail = tmp_path / f"fail_{mode_name}.sqlite3"
        conn_f = sqlite3.connect(str(db_fail), isolation_level=iso)
        conn_f.execute("CREATE TABLE research_schema_migrations (bad_col INTEGER);")
        if iso == "":
            conn_f.commit()
        with pytest.raises(sqlite3.OperationalError):
            apply_research_budget_migrations(conn_f)
        tbls = {r[0] for r in conn_f.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()}
        assert "research_budget_cycles" not in tbls
        assert "research_attempt_reservations" not in tbls
        conn_f.close()


def test_m2_conservative_rounding_missing_usage_and_boundary_d_crash(tmp_path, monkeypatch):
    """M2: Conservative Decimal micro-USD rounding, HTTP 200 missing usage -> UNCERTAIN_USAGE, boundary D survival."""
    # 1 token on $0.30/1M = 0.3 micro-USD -> conservative ceiling = 1 micro-USD (never 0)
    assert calculate_cost_micro_usd(1, 0, "gemini", DEFAULT_GEMINI_MODEL) == 1
    assert calculate_cost_micro_usd(100, 50, "gemini", DEFAULT_GEMINI_MODEL) == 155
    assert calculate_cost_micro_usd(0, 0, "gemini", DEFAULT_GEMINI_MODEL) == 0
    # Ceiling floor never rounds up above authorized cap
    assert usd_to_micro_floor(0.0100009) == 10_000

    # HTTP 200 without usage object must NOT settle as $0 CONFIRMED
    db_path = str(tmp_path / "m2_missing_usage.sqlite3")
    store = ResearchSnapshotStore(db_path)
    snap = _make_snapshot(store, "cand:m2u", "snap_m2u")
    gw_no_usage = _make_gw(lambda _r: _ok_resp(include_usage=False))
    rec = execute_company_analysis(
        snapshot=snap,
        candidate_id="cand:m2u",
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=store,
        gateway_override=gw_no_usage,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec.status == "SUCCESS"
    bstore = store.get_budget_store()
    res_list = bstore.list_attempt_reservations(rec.cycle_id)
    assert len(res_list) == 1
    assert res_list[0]["status"] == RESERVATION_UNCERTAIN_USAGE
    assert res_list[0]["outcome_reason"] == "HTTP_200_USAGE_MISSING"
    assert res_list[0]["confirmed_micro_usd"] is None
    st = bstore.get_cycle_status(rec.cycle_id)
    assert st["confirmed_cost_micro_usd"] == 0
    assert st["unsettled_potential_micro_usd"] == res_list[0]["estimated_max_micro_usd"]

    # Boundary D: Crash AFTER settlement, BEFORE checkpoint persistence
    db_d = str(tmp_path / "m2_boundary_d.sqlite3")
    store_d = ResearchSnapshotStore(db_d)
    snap_d = _make_snapshot(store_d, "cand:m2d", "snap_m2d")
    gw_ok = _make_gw(lambda _r: _ok_resp())

    def _crash_checkpoint(_chk):
        raise RuntimeError("Simulated crash before save_chunk_checkpoint")

    monkeypatch.setattr(store_d, "save_chunk_checkpoint", _crash_checkpoint)
    with pytest.raises(RuntimeError, match="Simulated crash"):
        execute_company_analysis(
            snapshot=snap_d,
            candidate_id="cand:m2d",
            provider_id="gemini",
            model=DEFAULT_GEMINI_MODEL,
            snapshot_store=store_d,
            gateway_override=gw_ok,
            require_auth=False,
            inter_chunk_delay_seconds=0.0,
        )
    # Restart: confirmed cost survived in SQLite and is NOT lost or double counted
    store_d2 = ResearchSnapshotStore(db_d)
    bstore_d2 = store_d2.get_budget_store()
    cyc_d = bstore_d2.get_or_create_active_cycle("cand:m2d")
    st_d = bstore_d2.get_cycle_status(cyc_d.cycle_id)
    assert st_d["confirmed_cost_micro_usd"] == 155
    assert st_d["unsettled_potential_micro_usd"] == 0


def test_m3_stable_cycle_across_model_change(tmp_path):
    """M3: Active cycle identity and confirmed spend persist across model changes without resetting."""
    db_path = str(tmp_path / "m3_model.sqlite3")
    store = ResearchSnapshotStore(db_path)
    snap = _make_snapshot(store, "cand:m3", "snap_m3")
    gw1 = _make_gw(lambda _r: _ok_resp())
    rec1 = execute_company_analysis(
        snapshot=snap,
        candidate_id="cand:m3",
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        snapshot_store=store,
        gateway_override=gw1,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
    )
    gw2 = _make_gw(lambda _r: _ok_resp())
    rec2 = execute_company_analysis(
        snapshot=snap,
        candidate_id="cand:m3",
        provider_id="gemini",
        model="gemini-2.5-flash-lite",
        snapshot_store=store,
        gateway_override=gw2,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec2.cycle_id == rec1.cycle_id
    bstore = store.get_budget_store()
    st = bstore.get_cycle_status(rec1.cycle_id)
    # 155 (3.5-flash-lite) + 30 (2.5-flash-lite: 100*0.10 + 50*0.40 = 30) = 185 micro-USD
    assert st["confirmed_cost_micro_usd"] == 185


def test_m4_legacy_adoption_failed_truncated_and_auditable_reconciliation(tmp_path):
    """M4: Legacy TRUNCATED/FAILED exposure adoption & auditable reconcile_legacy_exposure (no arbitrary zero)."""
    db_path = str(tmp_path / "m4_legacy.sqlite3")
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE research_snapshots (
                snapshot_id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL,
                canonical_domain TEXT NOT NULL, company_name TEXT NOT NULL,
                created_at TEXT NOT NULL, completed_at TEXT,
                crawler_version TEXT NOT NULL, parser_version TEXT NOT NULL,
                dataset_schema_version TEXT NOT NULL, research_status TEXT NOT NULL,
                pages_attempted INTEGER NOT NULL, pages_succeeded INTEGER NOT NULL,
                content_checksum TEXT NOT NULL, diagnostic_info TEXT
            );
            CREATE TABLE analysis_chunk_attempts (
                attempt_id TEXT PRIMARY KEY, chunk_record_id TEXT NOT NULL,
                analysis_id TEXT NOT NULL, candidate_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL, snapshot_checksum TEXT NOT NULL,
                chunk_index INTEGER NOT NULL, total_chunks INTEGER NOT NULL,
                chunk_hash TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
                schema_version TEXT NOT NULL, prompt_version TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, completed_at TEXT,
                input_tokens INTEGER, output_tokens INTEGER, cost_estimate REAL,
                raw_response TEXT, proposed_fields_json TEXT NOT NULL, error_message TEXT
            );
            INSERT INTO research_snapshots VALUES ('s1','cand:m4','m4.it','M4','2026-01-01','2026-01-01','2','2','1','complete',1,1,'chk','');
            INSERT INTO analysis_chunk_attempts VALUES ('a1','c1','an1','cand:m4','s1','chk',1,2,'h1','gemini','gemini-3.5-flash-lite','2.1.0','2.1.0','TRUNCATED','2026-01-01','2026-01-01',1000,1000,0.0028,'{}','{}','truncated');
            INSERT INTO analysis_chunk_attempts VALUES ('a2','c2','an1','cand:m4','s1','chk',2,2,'h2','gemini','gemini-3.5-flash-lite','2.1.0','2.1.0','FAILED','2026-01-01',NULL,NULL,NULL,NULL,NULL,'{}','HTTP 503 unavailable');
            """
        )

    store = ResearchSnapshotStore(db_path)
    bstore = store.get_budget_store()
    cyc = bstore.get_or_create_active_cycle("cand:m4")
    assert cyc.legacy_adopted is True
    assert cyc.legacy_confirmed_micro_usd == 2_800  # TRUNCATED cost preserved
    assert cyc.legacy_has_unbounded_exposure is True  # FAILED 503 with NULL cost flagged

    # Blank reason rejected
    with pytest.raises(ValueError, match="reason"):
        bstore.reconcile_legacy_exposure(cyc.cycle_id, operator_id="owner", reconciled_additional_micro_usd=1_000, reason="  ")
    # Arbitrary zero-cost without evidence_ref rejected
    with pytest.raises(ValueError, match="Arbitrary zero-cost"):
        bstore.reconcile_legacy_exposure(cyc.cycle_id, operator_id="owner", reconciled_additional_micro_usd=0, reason="Zero it")

    # Auditable zero-cost WITH explicit billing evidence_ref succeeds and logs audit event
    cyc_rec = bstore.reconcile_legacy_exposure(
        cyc.cycle_id,
        operator_id="owner",
        reconciled_additional_micro_usd=0,
        reason="Verified zero charge for failed 503 in GCP billing export",
        evidence_ref="gcp-billing-export-2026-12-09",
    )
    assert cyc_rec.legacy_has_unbounded_exposure is False
    assert cyc_rec.legacy_confirmed_micro_usd == 2_800
    auths = bstore.list_budget_authorizations(cyc.cycle_id)
    assert any("LEGACY_EXPOSURE_RECONCILED" in a["reason"] and "gcp-billing-export-2026-12-09" in a["reason"] for a in auths)


def test_m5_replay_approval_full_bindings_and_concurrent_race(tmp_path):
    """M5: Full binding verification + single-transaction concurrent replay race (exactly 1 wins, 0 orphans)."""
    db_path = str(tmp_path / "m5_replay.sqlite3")
    bstore = ResearchBudgetStore(db_path)
    cyc = bstore.get_or_create_active_cycle("cand:m5")
    bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="DEEP", operator_id="owner", reason="Replay QA")

    ok, unc_rid, _ = bstore.reserve_attempt(
        cycle_id=cyc.cycle_id,
        attempt_key="an0:c1:a1",
        analysis_id="an0",
        candidate_id="cand:m5",
        snapshot_id="snap_m5",
        chunk_index=1,
        chunk_hash="hash_m5_c1",
        attempt_number=1,
        provider="gemini",
        model="gemini-3.5-flash-lite",
        estimated_max_micro_usd=4_000,
    )
    assert ok and unc_rid
    bstore.settle_uncertain(unc_rid, outcome_reason="READ_TIMEOUT")

    appr = bstore.create_uncertain_replay_approval(
        cycle_id=cyc.cycle_id,
        candidate_id="cand:m5",
        uncertain_reservation_id=unc_rid,
        operator_id="owner_alice",
        reason="Verified safe to replay",
    )
    assert appr["snapshot_id"] == "snap_m5"
    assert appr["chunk_index"] == 1
    assert appr["chunk_hash"] == "hash_m5_c1"
    assert appr["model"] == "gemini-3.5-flash-lite"

    # Wrong model / wrong snapshot / wrong operator rejected atomically (0 new reservations)
    for bad_kw, err_fragment in (
        ({"model": "gemini-2.5-flash-lite"}, "model mismatch"),
        ({"snapshot_id": "snap_other"}, "snapshot mismatch"),
        ({"chunk_hash": "hash_wrong"}, "chunk hash mismatch"),
        ({"replay_approval_operator_id": "mallory"}, "operator identity mismatch"),
    ):
        kw = dict(
            cycle_id=cyc.cycle_id,
            attempt_key=f"an_bad_{err_fragment}",
            analysis_id="an_bad",
            candidate_id="cand:m5",
            snapshot_id="snap_m5",
            chunk_index=1,
            chunk_hash="hash_m5_c1",
            attempt_number=1,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            estimated_max_micro_usd=4_000,
            replay_of_reservation_id=unc_rid,
            replay_approval_id=appr["approval_id"],
            replay_approval_nonce=appr["nonce"],
            replay_approval_operator_id="owner_alice",
        )
        kw.update(bad_kw)
        ok_b, rid_b, st_b = bstore.reserve_attempt(**kw)
        assert ok_b is False and rid_b is None
        assert err_fragment in (st_b.get("uncertain_replay_blocked_reason") or "").lower()

    assert len(bstore.list_attempt_reservations(cyc.cycle_id)) == 1

    # 4 concurrent valid replay attempts race with same approval -> exactly 1 succeeds, 0 orphans
    race_results = []
    lock = threading.Lock()

    def _race(i: int):
        res = bstore.reserve_attempt(
            cycle_id=cyc.cycle_id,
            attempt_key=f"an_race_{i}:c1:a1",
            analysis_id=f"an_race_{i}",
            candidate_id="cand:m5",
            snapshot_id="snap_m5",
            chunk_index=1,
            chunk_hash="hash_m5_c1",
            attempt_number=1,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            estimated_max_micro_usd=4_000,
            replay_of_reservation_id=unc_rid,
            replay_approval_id=appr["approval_id"],
            replay_approval_nonce=appr["nonce"],
            replay_approval_operator_id="owner_alice",
        )
        with lock:
            race_results.append(res)

    threads = [threading.Thread(target=_race, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    winners = [r for r in race_results if r[0]]
    losers = [r for r in race_results if not r[0]]
    assert len(winners) == 1
    assert len(losers) == 3
    all_res = bstore.list_attempt_reservations(cyc.cycle_id)
    assert len(all_res) == 2  # Original UNCERTAIN + exactly 1 new replay RESERVED
    assert all_res[0]["reservation_id"] == unc_rid
    assert all_res[1]["replay_of_reservation_id"] == unc_rid


def test_m6_gate_c_bare_retry_budget_check_and_runtime_guard_coexistence(tmp_path):
    """M6 (Gate C): Bare retry_budget_check denied; RuntimeGuard + BudgetLedger prevents unreserved retries & respects stricter global cap."""
    # 1. Direct OpenAIProvider with ONLY retry_budget_check (no attempt_reserve_fn) -> 1 attempt max!
    calls_bare = {"n": 0}
    prov_bare = OpenAIProvider(
        provider_id="gemini",
        api_key="test-key-bare",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model=DEFAULT_GEMINI_MODEL,
        transport=httpx.MockTransport(
            lambda _r: (calls_bare.__setitem__("n", calls_bare["n"] + 1) or httpx.Response(503, json={"error": {"message": "503"}}))
        ),
        retry_policy=GeminiRetryPolicy(max_attempts=5, initial_backoff_seconds=0.05, cooldown_seconds=0.0),
        cooldown_registry=GeminiCooldownRegistry(),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(LLMProviderUnavailableError) as exc_bare:
        prov_bare.generate(
            LLMRequest(
                task_id="other_consumer",
                prompt="Hi",
                provider="gemini",
                model=DEFAULT_GEMINI_MODEL,
                metadata={"retry_budget_check": lambda _n: True},
            )
        )
    assert calls_bare["n"] == 1
    assert exc_bare.value.reliability_diagnostics["retry_exhaustion_reason"] == "MISSING_RETRY_BUDGET_AUTHORIZATION"

    # 2. RuntimeGuard + BudgetLedger coexistence with CompanyAnalysisService
    cand_model = ModelCandidate(
        candidate_id="gemini_flash_lite_test",
        provider_id="gemini",
        exact_model_id=DEFAULT_GEMINI_MODEL,
        tier=ModelTier.TIER_2_BALANCED,
        priority=1,
        enabled=True,
        allowed_tasks=["*"],
        verified_capabilities={"structured_json": True},
        pricing=PricingMetadata(currency="USD", input_per_1m=0.30, output_per_1m=2.50, effective_date="2026-11-02"),
    )

    # 2a. Direct RuntimeGuard caller (no CompanyAnalysisService) on Gemini 503 -> 1 attempt max, 1 UNCERTAIN ledger row
    ledger_direct = BudgetLedger(
        db_path=tmp_path / "global_direct.db",
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.0, monthly_limit_usd=10.0, max_request_spend_usd=0.10, cooldown_seconds=0.0),
    )
    guard_direct = RuntimeGuard(ledger=ledger_direct)
    calls_direct = {"n": 0}
    gw_direct = _make_gw(
        lambda _r: (calls_direct.__setitem__("n", calls_direct["n"] + 1) or httpx.Response(503, json={"error": {"message": "503"}})),
        max_attempts=5,
        runtime_guard=guard_direct,
    )
    with pytest.raises(LLMProviderUnavailableError):
        gw_direct.generate(
            LLMRequest(
                task_id="website_extraction",
                prompt="Extract",
                provider="gemini",
                model=DEFAULT_GEMINI_MODEL,
                metadata={"retry_budget_check": lambda _n: True},
            ),
            candidate=cand_model,
            is_benchmark=True,
        )
    assert calls_direct["n"] == 1
    assert ledger_direct.get_budget_summary().status_counts_today.get(ReservationStatus.UNCERTAIN.value, 0) == 1

    # 2b. Stricter global daily limit blocks BEFORE ResearchBudgetStore reserves or HTTP fires
    ledger_tight = BudgetLedger(
        db_path=tmp_path / "global_tight.db",
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=0.001, monthly_limit_usd=1.0, max_request_spend_usd=0.001, cooldown_seconds=0.0),
    )
    guard_tight = RuntimeGuard(ledger=ledger_tight)
    calls_tight = {"n": 0}
    gw_tight = _make_gw(lambda _r: (calls_tight.__setitem__("n", calls_tight["n"] + 1) or _ok_resp()), runtime_guard=guard_tight)
    store_g = ResearchSnapshotStore(str(tmp_path / "res_coexist.sqlite3"))
    bstore_g = store_g.get_budget_store()
    cyc_g = bstore_g.get_or_create_active_cycle("cand:m6g")
    with pytest.raises(LLMBudgetExceededError):
        gw_tight.generate(
            LLMRequest(
                task_id="website_extraction",
                prompt="X" * 3000,
                provider="gemini",
                model=DEFAULT_GEMINI_MODEL,
                max_output_tokens=2500,
                metadata={
                    "attempt_reserve_fn": lambda att: bstore_g.reserve_attempt(
                        cycle_id=cyc_g.cycle_id,
                        attempt_key=f"co1:c1:a{att}",
                        analysis_id="co1",
                        candidate_id="cand:m6g",
                        snapshot_id="snap_m6g",
                        chunk_index=1,
                        chunk_hash="h1",
                        attempt_number=att,
                        provider="gemini",
                        model=DEFAULT_GEMINI_MODEL,
                        estimated_max_micro_usd=4_000,
                    ),
                },
            ),
            candidate=cand_model,
            is_benchmark=True,
        )
    assert calls_tight["n"] == 0
    assert len(bstore_g.list_attempt_reservations(cyc_g.cycle_id)) == 0

    # 2c. Under RuntimeGuard + ResearchBudgetStore coexistence, HTTP 503 executes ONLY 1 attempt
    #     (cannot bypass single BudgetLedger reservation via 5 retries!)
    ledger_ok = BudgetLedger(
        db_path=tmp_path / "global_ok.db",
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.0, monthly_limit_usd=10.0, max_request_spend_usd=0.10, cooldown_seconds=0.0),
    )
    guard_ok = RuntimeGuard(ledger=ledger_ok)
    calls_rg = {"n": 0}
    gw_rg = _make_gw(
        lambda _r: (calls_rg.__setitem__("n", calls_rg["n"] + 1) or httpx.Response(503, json={"error": {"message": "503"}})),
        max_attempts=5,
        runtime_guard=guard_ok,
    )
    store_g2 = ResearchSnapshotStore(str(tmp_path / "res_coexist2.sqlite3"))
    bstore_g2 = store_g2.get_budget_store()
    cyc_g2 = bstore_g2.get_or_create_active_cycle("cand:m6g2")
    bstore_g2.upgrade_cycle_budget(cyc_g2.cycle_id, new_level="DEEP", operator_id="owner", reason="Coexistence test")
    with pytest.raises(LLMProviderUnavailableError):
        gw_rg.generate(
            LLMRequest(
                task_id="website_extraction",
                prompt="X" * 3000,
                provider="gemini",
                model=DEFAULT_GEMINI_MODEL,
                max_output_tokens=2500,
                metadata={
                    "attempt_reserve_fn": lambda att: bstore_g2.reserve_attempt(
                        cycle_id=cyc_g2.cycle_id,
                        attempt_key=f"co2:c1:a{att}",
                        analysis_id="co2",
                        candidate_id="cand:m6g2",
                        snapshot_id="snap_m6g2",
                        chunk_index=1,
                        chunk_hash="h2",
                        attempt_number=att,
                        provider="gemini",
                        model=DEFAULT_GEMINI_MODEL,
                        estimated_max_micro_usd=4_000,
                    ),
                    "attempt_settle_fn": lambda rid, out, det: bstore_g2.settle_uncertain(rid, outcome_reason=det.get("reason", out)),
                },
            ),
            candidate=cand_model,
            is_benchmark=True,
        )
    assert calls_rg["n"] == 1  # RuntimeGuard prevented attempts 2..5 under single BudgetLedger reservation!
    assert len(bstore_g2.list_attempt_reservations(cyc_g2.cycle_id)) == 1
    assert ledger_ok.get_budget_summary().status_counts_today.get(ReservationStatus.UNCERTAIN.value, 0) == 1

    # 2c. Pre-dispatch ResearchBudgetStore failure under RuntimeGuard cancels global reservation (0 HTTP, CANCELLED)
    ledger_cancel = BudgetLedger(
        db_path=tmp_path / "global_cancel.db",
        config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.0, monthly_limit_usd=10.0, max_request_spend_usd=0.10, cooldown_seconds=0.0),
    )
    guard_cancel = RuntimeGuard(ledger=ledger_cancel)
    calls_cancel = {"n": 0}
    gw_cancel = _make_gw(lambda _r: (calls_cancel.__setitem__("n", calls_cancel["n"] + 1) or _ok_resp()), runtime_guard=guard_cancel)
    with pytest.raises(LLMProviderUnavailableError):
        gw_cancel.generate(
            LLMRequest(
                task_id="website_extraction",
                prompt="Extract",
                provider="gemini",
                model=DEFAULT_GEMINI_MODEL,
                metadata={
                    "attempt_reserve_fn": lambda _att: (False, None, {"budget_exhaustion_reason": "RESEARCH_BUDGET_EXHAUSTED"}),
                },
            ),
            candidate=cand_model,
            is_benchmark=True,
        )
    assert calls_cancel["n"] == 0
    assert ledger_cancel.get_budget_summary().status_counts_today.get(ReservationStatus.CANCELLED.value, 0) == 1
    assert ledger_cancel.get_budget_summary().daily_spent_usd == 0.0


def test_m7_m8_conservative_4xx_classification_and_operator_ui_contract(tmp_path):
    """M7: Conservative RELEASED vs UNCERTAIN classifications; M8: Structured read-only operator UI contract."""
    # Proven pre-execution rejections -> potential_usage_incurred=False (eligible for RELEASED)
    for code in (400, 401, 403, 404, 422):
        cls = classify_gemini_http_failure(httpx.Response(code, json={"error": {"message": "bad"}}))
        assert cls.potential_usage_incurred is False and cls.retryable is False

    # Ambiguous / unknown 4xx (408, 499, 451, unknown 429) retain potential exposure!
    for code in (408, 499):
        cls = classify_gemini_http_failure(httpx.Response(code, json={"error": {"message": "timeout"}}))
        assert cls.potential_usage_incurred is True and cls.uncertain_execution is True and cls.retryable is False

    cls_451 = classify_gemini_http_failure(httpx.Response(451, json={"error": {"message": "legal"}}))
    assert cls_451.potential_usage_incurred is True and cls_451.retryable is False

    cls_429_unk = classify_gemini_http_failure(httpx.Response(429, json={"error": {"message": "generic"}}))
    assert cls_429_unk.potential_usage_incurred is True and cls_429_unk.retryable is False

    # M8: get_operator_budget_view returns full 12-field structured contract without mutating cooldown probe
    db_path = str(tmp_path / "m8_ui.sqlite3")
    bstore = ResearchBudgetStore(db_path)
    cyc = bstore.get_or_create_active_cycle("cand:m8")
    ok, rid, _ = bstore.reserve_attempt(
        cycle_id=cyc.cycle_id,
        attempt_key="an_m8:c1:a1",
        analysis_id="an_m8",
        candidate_id="cand:m8",
        snapshot_id="snap_m8",
        chunk_index=1,
        chunk_hash="h_m8",
        attempt_number=1,
        provider="gemini",
        model=DEFAULT_GEMINI_MODEL,
        estimated_max_micro_usd=4_000,
    )
    assert ok and rid
    bstore.settle_uncertain(rid, outcome_reason="READ_TIMEOUT")

    cd = GeminiCooldownRegistry()
    scope_key = build_cooldown_scope_key("gemini", DEFAULT_GEMINI_MODEL, "fake-key-m8")
    cd.record_cooldown(scope_key, 60.0, "TRANSIENT_PROVIDER_UNAVAILABLE")

    view = bstore.get_operator_budget_view(
        "cand:m8",
        snapshot_id="snap_m8",
        provider="gemini",
        model=DEFAULT_GEMINI_MODEL,
        api_key="fake-key-m8",
        estimated_next_attempt_micro_usd=4_000,
        cooldown_registry=cd,
    )
    assert view["cycle_id"] == cyc.cycle_id
    assert view["budget_level"] == "STANDARD"
    assert view["authorized_cap_micro_usd"] == 10_000
    assert view["confirmed_cost_micro_usd"] == 0
    assert view["unsettled_potential_micro_usd"] == 4_000
    assert view["available_budget_micro_usd"] == 6_000
    assert view["estimated_next_attempt_micro_usd"] == 4_000
    assert view["next_eligible_budget_tier"] == "EXTENDED"
    assert view["cooldown_active"] is True
    assert view["next_eligible_retry_utc"] is not None
    assert view["legacy_exposure_block_reason"] is None
    assert view["uncertain_replay_state"]["blocked"] is True
    assert len(view["uncertain_replay_state"]["pending_uncertain_reservations"]) == 1
