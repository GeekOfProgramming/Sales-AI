"""
tests/test_gemini_reliability_02e_durable_budget.py
Focused safety QA for PHASE-02R-02E:
- Additive schema migration, legacy adoption, idempotency, rollback
- Adaptive cumulative cycles ($0.010 -> $0.025 -> $0.050 max)
- Durable per-attempt reservations, settlement, crash/restart survival, concurrency
- Durable SQLite nonce consumption
- Explicit single-use uncertain replay approval (require_auth alone cannot replay)
- Gate C: non-research / direct OpenAIProvider & RuntimeGuard retry protection
"""
from __future__ import annotations

import json
import sqlite3
import threading
import pytest
import httpx

from sales_engine.llm_gateway.config import GatewayConfig
from sales_engine.llm_gateway.contracts import LLMRequest
from sales_engine.llm_gateway.errors import LLMProviderUnavailableError
from sales_engine.llm_gateway.gemini_reliability import (
    GLOBAL_GEMINI_COOLDOWN,
    GeminiCooldownRegistry,
    GeminiRetryPolicy,
)
from sales_engine.llm_gateway.interface import LLMProviderGateway
from sales_engine.llm_gateway.providers.openai_provider import OpenAIProvider
from sales_engine.llm_gateway.registry import ProviderRegistry
from sales_engine.research.company_analysis_service import (
    LEAD_REGISTER_13_FIELDS_SCHEMA,
    execute_company_analysis,
)
from sales_engine.research.pricing_config import (
    DEFAULT_GEMINI_MODEL,
    generate_analysis_auth_token,
    verify_analysis_auth_token,
)
from sales_engine.research.research_budget import (
    BUDGET_LEVELS_MICRO_USD,
    MAX_CYCLE_MICRO_USD,
    MIGRATION_VERSION,
    RESERVATION_CONFIRMED,
    RESERVATION_RELEASED,
    RESERVATION_RESERVED,
    RESERVATION_UNCERTAIN_USAGE,
    ResearchBudgetStore,
    apply_research_budget_migrations,
    usd_to_micro_ceil,
)
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore


@pytest.fixture(autouse=True)
def _clean_cooldown():
    GLOBAL_GEMINI_COOLDOWN.clear()
    yield
    GLOBAL_GEMINI_COOLDOWN.clear()


def _valid_13_fields(name: str = "Acme BIM Srl", url: str = "https://acme-bim.it/p1") -> dict:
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


def _ok_resp(content_obj=None, prompt_tokens=100, completion_tokens=50) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-02e",
            "model": DEFAULT_GEMINI_MODEL,
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(content_obj or _valid_13_fields()),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
        },
    )


def _make_gw(handler, *, max_attempts=5, cooldown_seconds=0.0):
    prov = OpenAIProvider(
        provider_id="gemini",
        api_key="test-key-02e",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model=DEFAULT_GEMINI_MODEL,
        transport=httpx.MockTransport(handler),
        retry_policy=GeminiRetryPolicy(
            max_attempts=max_attempts,
            initial_backoff_seconds=0.1,
            cooldown_seconds=cooldown_seconds,
        ),
        cooldown_registry=GeminiCooldownRegistry(),
        sleep_fn=lambda _s: None,
        rng_fn=lambda _a, _b: 0.0,
    )
    reg = ProviderRegistry()
    reg.register(prov)
    return LLMProviderGateway(config=GatewayConfig(default_provider="gemini", enabled=True), registry=reg)


def _make_snapshot(store: ResearchSnapshotStore, cid: str, sid: str, num_pages: int = 1, chars: int = 4000):
    pages = [
        PageEvidence(
            snapshot_id=sid,
            evidence_id=f"ev_{sid}_{i}",
            requested_url=f"https://acme-bim.it/p{i}",
            resolved_url=f"https://acme-bim.it/p{i}",
            page_type="about" if i == 1 else "services",
            http_status=200,
            retrieved_at="2026-12-09T12:00:00+00:00",
            title=f"Page {i}",
            meta_description="BIM firm",
            cleaned_text="Observed BIM Revit " + ("X" * chars),
            retrieval_status="FETCH_SUCCESS",
            content_sha256=f"sha_{sid}_{i}",
        )
        for i in range(1, num_pages + 1)
    ]
    return store.create_snapshot(
        candidate_id=cid,
        canonical_domain="acme-bim.it",
        company_name="Acme BIM Srl",
        pages=pages,
        research_status="complete",
        snapshot_id=sid,
    )


def test_01_fresh_init_legacy_migration_idempotency_and_rollback(tmp_path):
    """Fresh init, legacy schema migration, repeated idempotency, and rollback on failure."""
    # 1. Fresh DB
    db_fresh = tmp_path / "fresh.sqlite3"
    store = ResearchSnapshotStore(str(db_fresh))
    with sqlite3.connect(str(db_fresh)) as conn:
        vers = [r[0] for r in conn.execute("SELECT version FROM research_schema_migrations;").fetchall()]
        assert MIGRATION_VERSION in vers
        cols = {r[1] for r in conn.execute("PRAGMA table_info(company_analysis_records);").fetchall()}
        assert {"cycle_id", "budget_level", "authorized_cap_micro_usd"}.issubset(cols)

    # 2. Legacy DB with existing historical row & cost > $0.050 preserved intact
    db_legacy = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(str(db_legacy)) as conn:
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
            CREATE TABLE company_analysis_records (
                analysis_id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL, provider TEXT NOT NULL,
                model TEXT NOT NULL, created_at TEXT NOT NULL,
                status TEXT NOT NULL, proposed_fields_json TEXT NOT NULL,
                raw_response_text TEXT, input_tokens INTEGER, output_tokens INTEGER,
                cost_estimate REAL, diagnostic_info TEXT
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
            INSERT INTO research_snapshots VALUES ('s1','cand:leg','leg.it','Leg','2026-01-01','2026-01-01','1','1','1','complete',1,1,'chk','');
            INSERT INTO company_analysis_records VALUES ('an1','cand:leg','s1','gemini','gemini-3.5-flash-lite','2026-01-01','SUCCESS','{}','',1000,500,0.062,'ok');
            INSERT INTO analysis_chunk_attempts VALUES ('att1','cr1','an1','cand:leg','s1','chk',1,1,'h1','gemini','gemini-3.5-flash-lite','2','2','COMPLETED','2026-01-01','2026-01-01',1000,500,0.062,'{}','{}',NULL);
            """
        )
    # Migrate twice (idempotent)
    ResearchSnapshotStore(str(db_legacy))
    ResearchSnapshotStore(str(db_legacy))
    bstore = ResearchBudgetStore(str(db_legacy))
    cyc = bstore.get_or_create_active_cycle("cand:leg")
    assert cyc.legacy_adopted is True
    assert cyc.legacy_confirmed_micro_usd == 62_000  # $0.062 preserved, not reset to $0.050
    assert cyc.authorized_cap_micro_usd == 10_000    # Starts at STANDARD $0.010

    # 3. Rollback on migration failure (incompatible research_schema_migrations table)
    db_fail = tmp_path / "fail_mig.sqlite3"
    conn_f = sqlite3.connect(str(db_fail), isolation_level=None)
    conn_f.execute("CREATE TABLE research_schema_migrations (bad_col INTEGER);")
    with pytest.raises(sqlite3.OperationalError):
        apply_research_budget_migrations(conn_f)
    # Verify rollback: research_budget_cycles must NOT have been committed
    tbls = [r[0] for r in conn_f.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()]
    assert "research_budget_cycles" not in tbls
    conn_f.close()


def test_02_adaptive_tiers_upgrades_and_ceiling_enforcement(tmp_path):
    """0.010 initial -> explicit upgrade to 0.025 and 0.050; reject >0.050 and unauthenticated upgrades."""
    bstore = ResearchBudgetStore(str(tmp_path / "tiers.sqlite3"))
    c1 = bstore.get_or_create_active_cycle("cand:tier")
    assert c1.budget_level == "STANDARD"
    assert c1.authorized_cap_micro_usd == BUDGET_LEVELS_MICRO_USD["STANDARD"] == 10_000

    # One active cycle per candidate (repeated calls return same cycle_id)
    c1_again = bstore.get_or_create_active_cycle("cand:tier")
    assert c1_again.cycle_id == c1.cycle_id

    # Unauthenticated upgrade rejected
    with pytest.raises(ValueError, match="operator_id"):
        bstore.upgrade_cycle_budget(c1.cycle_id, new_level="EXTENDED", operator_id="", reason="need more")

    # Unsupported / >0.050 tier rejected
    with pytest.raises(ValueError, match="Unsupported budget level"):
        bstore.upgrade_cycle_budget(c1.cycle_id, new_level="UNLIMITED", operator_id="owner", reason="bad")

    # Upgrade STANDARD -> EXTENDED ($0.025) replaces ceiling (cumulative, not additive)
    c2 = bstore.upgrade_cycle_budget(c1.cycle_id, new_level="EXTENDED", operator_id="owner", reason="Complex site")
    assert c2.authorized_cap_micro_usd == 25_000
    assert c2.budget_level == "EXTENDED"

    # Upgrade EXTENDED -> DEEP ($0.050)
    c3 = bstore.upgrade_cycle_budget(c1.cycle_id, new_level="DEEP", operator_id="owner", reason="Full crawl")
    assert c3.authorized_cap_micro_usd == MAX_CYCLE_MICRO_USD == 50_000

    # Downgrade or same-level rejected
    with pytest.raises(ValueError, match="must exceed current ceiling"):
        bstore.upgrade_cycle_budget(c1.cycle_id, new_level="EXTENDED", operator_id="owner", reason="down")

    # Audit history records initial + 2 upgrades
    hist = bstore.list_budget_authorizations(c1.cycle_id)
    assert len(hist) == 3
    assert hist[1]["previous_cap_micro_usd"] == 10_000
    assert hist[1]["new_cap_micro_usd"] == 25_000
    assert hist[2]["new_cap_micro_usd"] == 50_000


def test_03_atomic_concurrent_reservations_crash_and_duplicate_settlement(tmp_path):
    """Concurrent reservations race safely; crash before/after dispatch; duplicate settlement prevented."""
    db_path = str(tmp_path / "conc_res.sqlite3")
    bstore = ResearchBudgetStore(db_path)
    cyc = bstore.get_or_create_active_cycle("cand:conc")  # $0.010 = 10_000 micro

    # 4 threads each try to reserve 6_000 micro ($0.006) against $0.010 ceiling -> exactly 1 succeeds
    results = []
    lock = threading.Lock()

    def worker(idx: int):
        ok, rid, st = bstore.reserve_attempt(
            cycle_id=cyc.cycle_id,
            attempt_key=f"an1:c1:a{idx}",
            analysis_id="an1",
            candidate_id="cand:conc",
            snapshot_id="s1",
            chunk_index=1,
            chunk_hash="h1",
            attempt_number=idx,
            provider="gemini",
            model=DEFAULT_GEMINI_MODEL,
            estimated_max_micro_usd=6_000,
        )
        with lock:
            results.append((ok, rid, st))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    winners = [r for r in results if r[0]]
    losers = [r for r in results if not r[0]]
    assert len(winners) == 1
    assert len(losers) == 3
    assert all(r[2]["budget_exhaustion_reason"] == "RESEARCH_BUDGET_EXHAUSTED" for r in losers)

    win_rid = winners[0][1]

    # Simulate server restart (new store instance) before settlement: RESERVED stays in unsettled exposure!
    bstore_restarted = ResearchBudgetStore(db_path)
    st_after_restart = bstore_restarted.get_cycle_status(cyc.cycle_id)
    assert st_after_restart["unsettled_potential_micro_usd"] == 6_000
    assert st_after_restart["available_budget_micro_usd"] == 4_000

    # Settle confirmed once; second settle returns False (no double counting)
    assert bstore_restarted.settle_confirmed(win_rid, confirmed_micro_usd=2_000, input_tokens=100, output_tokens=50) is True
    assert bstore_restarted.settle_confirmed(win_rid, confirmed_micro_usd=2_000, input_tokens=100, output_tokens=50) is False
    st_settled = bstore_restarted.get_cycle_status(cyc.cycle_id)
    assert st_settled["confirmed_cost_micro_usd"] == 2_000
    assert st_settled["unsettled_potential_micro_usd"] == 0
    assert st_settled["available_budget_micro_usd"] == 8_000


def test_04_durable_nonce_consumption_across_restart(tmp_path):
    """Single-use auth nonce is persisted in SQLite and rejected even after process restart."""
    db_path = str(tmp_path / "nonce.sqlite3")
    bstore1 = ResearchBudgetStore(db_path)
    tok = generate_analysis_auth_token(
        candidate_id="cand:n1",
        snapshot_id="s1",
        provider="gemini",
        model=DEFAULT_GEMINI_MODEL,
        max_budget_usd=0.010,
    )
    ok1, cap1, err1 = verify_analysis_auth_token(
        auth_token=tok,
        candidate_id="cand:n1",
        snapshot_id="s1",
        provider="gemini",
        model=DEFAULT_GEMINI_MODEL,
        mark_used=True,
        budget_store=bstore1,
        operator_id="owner",
    )
    assert ok1 is True and cap1 == 0.010 and err1 is None

    # Clear in-memory nonce set to simulate server restart; durable SQLite table must still reject replay!
    from sales_engine.research import pricing_config
    pricing_config._USED_AUTH_NONCES.clear()

    bstore2 = ResearchBudgetStore(db_path)
    ok2, _, err2 = verify_analysis_auth_token(
        auth_token=tok,
        candidate_id="cand:n1",
        snapshot_id="s1",
        provider="gemini",
        model=DEFAULT_GEMINI_MODEL,
        mark_used=True,
        budget_store=bstore2,
        operator_id="owner",
    )
    assert ok2 is False
    assert "replay" in (err2 or "").lower()


def test_05_failed_503_retains_exposure_across_resume_and_never_auto_upgrades(tmp_path):
    """
    HTTP 503 failed attempts persist UNCERTAIN_USAGE reservations.
    Resume retains exposure across runs & restarts, halts with RESEARCH_BUDGET_EXHAUSTED
    before HTTP dispatch, and never auto-upgrades $0.010 -> $0.025.
    """
    db_path = str(tmp_path / "resume_503.sqlite3")
    store = ResearchSnapshotStore(db_path)
    snap = _make_snapshot(store, "cand:503dur", "snap_503dur", num_pages=1, chars=4000)

    calls = {"n": 0}

    def h503(_req):
        calls["n"] += 1
        return httpx.Response(503, json={"error": {"message": "Overloaded"}})

    gw = _make_gw(h503, max_attempts=5, cooldown_seconds=0.0)
    # Chunk est includes 2500 max_output_tokens + schema (~$0.0071) -> $0.010 STANDARD allows 1 attempt, blocks attempt 2 pre-dispatch!
    rec1 = execute_company_analysis(
        snapshot=snap,
        candidate_id="cand:503dur",
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=store,
        gateway_override=gw,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec1.status == "RESEARCH_BUDGET_EXHAUSTED"
    assert calls["n"] == 1
    assert rec1.budget_level == "STANDARD"
    assert rec1.budget_status["budget_exhaustion_reason"] == "RESEARCH_BUDGET_EXHAUSTED"
    assert rec1.budget_status["next_eligible_budget_tier"] == "EXTENDED"

    # Simulate restart & Resume with fresh store + new snapshot -> still blocked (0 HTTP calls)!
    store_restarted = ResearchSnapshotStore(db_path)
    snap2 = _make_snapshot(store_restarted, "cand:503dur", "snap_503dur_2", num_pages=1, chars=4000)
    calls_r2 = {"n": 0}
    gw2 = _make_gw(lambda _r: (calls_r2.__setitem__("n", calls_r2["n"] + 1) or _ok_resp()))
    rec2 = execute_company_analysis(
        snapshot=snap2,
        candidate_id="cand:503dur",
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=store_restarted,
        gateway_override=gw2,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec2.status == "RESEARCH_BUDGET_EXHAUSTED"
    assert calls_r2["n"] == 0  # Stopped BEFORE HTTP dispatch
    assert rec2.cycle_id == rec1.cycle_id  # New snapshot did NOT reset cycle!

    # Explicit operator upgrade to EXTENDED ($0.025) unblocks Resume cleanly
    bstore = store_restarted.get_budget_store()
    bstore.upgrade_cycle_budget(rec1.cycle_id, new_level="EXTENDED", operator_id="owner", reason="Allow retry")
    rec3 = execute_company_analysis(
        snapshot=snap2,
        candidate_id="cand:503dur",
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=store_restarted,
        gateway_override=gw2,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec3.status == "SUCCESS"
    assert calls_r2["n"] == 1


def test_06_fresh_auth_cannot_replay_uncertain_explicit_single_use_approval_required(tmp_path):
    """
    Gate B: Fresh require_auth=True token does NOT permit uncertain replay.
    Explicit single-use uncertain_replay_approval bound to reservation_id allows exactly 1 replay.
    """
    db_path = str(tmp_path / "unc_replay.sqlite3")
    store = ResearchSnapshotStore(db_path)
    bstore = store.get_budget_store()
    snap = _make_snapshot(store, "cand:unc", "snap_unc", num_pages=1, chars=4000)
    cyc = bstore.get_or_create_active_cycle("cand:unc")
    bstore.upgrade_cycle_budget(cyc.cycle_id, new_level="EXTENDED", operator_id="owner", reason="Room for replay")

    # 1. ReadTimeout -> UNCERTAIN_USAGE reservation + UNCERTAIN_TIMEOUT checkpoint
    def h_rt(req):
        raise httpx.ReadTimeout("timeout", request=req)

    gw_rt = _make_gw(h_rt, max_attempts=3)
    tok1 = generate_analysis_auth_token("cand:unc", "snap_unc", "gemini", DEFAULT_GEMINI_MODEL, 0.025)
    rec1 = execute_company_analysis(
        snapshot=snap,
        candidate_id="cand:unc",
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=store,
        gateway_override=gw_rt,
        auth_token=tok1,
        require_auth=True,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec1.status == "TIMEOUT"
    unc_res = bstore.get_latest_uncertain_reservation(
        candidate_id="cand:unc",
        snapshot_id="snap_unc",
        chunk_index=1,
        chunk_hash=store.get_chunk_checkpoints("cand:unc", "snap_unc", "gemini", DEFAULT_GEMINI_MODEL)[0].chunk_hash,
    )
    assert unc_res is not None
    assert unc_res["status"] == RESERVATION_UNCERTAIN_USAGE

    # 2. Fresh auth_token ALONE (require_auth=True) MUST be refused (0 HTTP calls)!
    calls_replay = {"n": 0}
    gw_ok = _make_gw(lambda _r: (calls_replay.__setitem__("n", calls_replay["n"] + 1) or _ok_resp()))
    tok2 = generate_analysis_auth_token("cand:unc", "snap_unc", "gemini", DEFAULT_GEMINI_MODEL, 0.025)
    rec_blocked = execute_company_analysis(
        snapshot=snap,
        candidate_id="cand:unc",
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=store,
        gateway_override=gw_ok,
        auth_token=tok2,
        require_auth=True,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec_blocked.status == "TIMEOUT"
    assert calls_replay["n"] == 0
    assert rec_blocked.budget_status["uncertain_replay_blocked_reason"] is not None

    # 3. Explicit single-use operator approval bound to unc_res permits exactly 1 replay
    approval = bstore.create_uncertain_replay_approval(
        cycle_id=cyc.cycle_id,
        candidate_id="cand:unc",
        uncertain_reservation_id=unc_res["reservation_id"],
        operator_id="owner",
        reason="Verified no upstream charge",
    )
    tok3 = generate_analysis_auth_token("cand:unc", "snap_unc", "gemini", DEFAULT_GEMINI_MODEL, 0.025)
    rec_ok = execute_company_analysis(
        snapshot=snap,
        candidate_id="cand:unc",
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=store,
        gateway_override=gw_ok,
        auth_token=tok3,
        require_auth=True,
        uncertain_replay_approval={"approval_id": approval["approval_id"], "nonce": approval["nonce"]},
        inter_chunk_delay_seconds=0.0,
    )
    assert rec_ok.status == "SUCCESS"
    assert calls_replay["n"] == 1
    # Original uncertain reservation remains in history alongside new confirmed replay reservation
    all_res = bstore.list_attempt_reservations(cyc.cycle_id)
    assert len(all_res) == 2
    assert all_res[0]["status"] == RESERVATION_UNCERTAIN_USAGE
    assert all_res[1]["status"] == RESERVATION_CONFIRMED
    assert all_res[1]["replay_of_reservation_id"] == unc_res["reservation_id"]

    # 4. Reusing the same approval fails closed
    ok_reuse, msg_reuse = bstore.consume_uncertain_replay_approval(
        approval_id=approval["approval_id"],
        nonce=approval["nonce"],
        candidate_id="cand:unc",
        uncertain_reservation_id=unc_res["reservation_id"],
        new_reservation_id="res_dummy",
    )
    assert ok_reuse is False
    assert "already been consumed" in msg_reuse


def test_07_legacy_unknown_historical_cost_blocks_until_reconciled(tmp_path):
    """Historical UNCERTAIN_TIMEOUT blocks further paid requests until explicit reconciliation."""
    db_path = str(tmp_path / "leg_unk.sqlite3")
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
            INSERT INTO research_snapshots VALUES ('s_old','cand:unkleg','u.it','U','2026-01-01','2026-01-01','1','1','1','complete',1,1,'chk','');
            INSERT INTO analysis_chunk_attempts VALUES ('att_u','cr1','an0','cand:unkleg','s_old','chk',1,1,'h1','gemini','gemini-3.5-flash-lite','2','2','UNCERTAIN_TIMEOUT','2026-01-01',NULL,NULL,NULL,NULL,NULL,'{}','timeout');
            """
        )
    store = ResearchSnapshotStore(db_path)
    snap_new = _make_snapshot(store, "cand:unkleg", "s_new", num_pages=1, chars=2000)
    calls = {"n": 0}
    gw = _make_gw(lambda _r: (calls.__setitem__("n", calls["n"] + 1) or _ok_resp()))

    rec_blocked = execute_company_analysis(
        snapshot=snap_new,
        candidate_id="cand:unkleg",
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=store,
        gateway_override=gw,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec_blocked.status == "RESEARCH_BUDGET_EXHAUSTED"
    assert calls["n"] == 0
    assert rec_blocked.budget_status["budget_exhaustion_reason"] == "LEGACY_UNBOUNDED_EXPOSURE"

    # Reconcile legacy exposure -> unblocks cleanly
    bstore = store.get_budget_store()
    bstore.reconcile_legacy_exposure(
        rec_blocked.cycle_id,
        operator_id="owner",
        reconciled_additional_micro_usd=2_000,
        reason="Reconciled from GCP billing",
    )
    rec_ok = execute_company_analysis(
        snapshot=snap_new,
        candidate_id="cand:unkleg",
        provider_id="gemini",
        model=DEFAULT_GEMINI_MODEL,
        snapshot_store=store,
        gateway_override=gw,
        require_auth=False,
        inter_chunk_delay_seconds=0.0,
    )
    assert rec_ok.status == "SUCCESS"
    assert calls["n"] == 1


def test_08_gate_c_direct_openai_provider_and_non_gemini_isolation():
    """
    Gate C: Direct OpenAIProvider callers without retry_budget_check or attempt_reserve_fn
    must NOT obtain unreserved paid retries (1 attempt max, MISSING_RETRY_BUDGET_AUTHORIZATION).
    Non-Gemini providers remain unchanged.
    """
    calls_g = {"n": 0}
    prov_g = OpenAIProvider(
        provider_id="gemini",
        api_key="test-key-gatec",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        allowed_hosts={"generativelanguage.googleapis.com"},
        default_model=DEFAULT_GEMINI_MODEL,
        transport=httpx.MockTransport(
            lambda _r: (calls_g.__setitem__("n", calls_g["n"] + 1) or httpx.Response(503, json={"error": {"message": "503"}}))
        ),
        retry_policy=GeminiRetryPolicy(max_attempts=5, initial_backoff_seconds=0.1, cooldown_seconds=0.0),
        cooldown_registry=GeminiCooldownRegistry(),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(LLMProviderUnavailableError) as exc_g:
        prov_g.generate(LLMRequest(task_id="other_task", prompt="Hello", provider="gemini", model=DEFAULT_GEMINI_MODEL))
    assert calls_g["n"] == 1
    assert exc_g.value.reliability_diagnostics["retry_exhaustion_reason"] == "MISSING_RETRY_BUDGET_AUTHORIZATION"

    # Non-Gemini provider remains single-attempt without Gemini diagnostics
    calls_o = {"n": 0}
    prov_o = OpenAIProvider(
        provider_id="openai",
        api_key="sk-test",
        base_url="https://api.openai.com/v1",
        allowed_hosts={"api.openai.com"},
        default_model="gpt-4o-mini",
        transport=httpx.MockTransport(
            lambda _r: (calls_o.__setitem__("n", calls_o["n"] + 1) or httpx.Response(503, json={"error": {"message": "503"}}))
        ),
    )
    with pytest.raises(LLMProviderUnavailableError) as exc_o:
        prov_o.generate(LLMRequest(task_id="other_task", prompt="Hello", provider="openai", model="gpt-4o-mini"))
    assert calls_o["n"] == 1
    assert not hasattr(exc_o.value, "reliability_diagnostics")
