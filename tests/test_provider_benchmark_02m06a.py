"""
tests/test_provider_benchmark_02m06a.py
PHASE-02M-06A: Focused synthetic QA for Six-Provider Benchmark Foundation.

Zero live API calls, zero live model listing, zero paid usage.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from sales_engine.research.intelligent_page_selector import RESEARCH_13_FIELDS
from sales_engine.research.provider_benchmark import (
    BENCHMARK_FIXTURES,
    BenchmarkWeights,
    build_live_benchmark_execution_matrix,
    build_six_provider_benchmark_matrix,
    evaluate_benchmark_case,
    run_mocked_provider_benchmark,
)
from sales_engine.research.research_budget import ResearchBudgetStore
from sales_engine.research.research_commits import build_research_commits_history
from sales_engine.research.research_store import CompanyAnalysisRecord, ResearchSnapshotStore


def test_benchmark_fixtures_multilingual_and_archetype_coverage():
    langs = {f.language for f in BENCHMARK_FIXTURES}
    archetypes = {f.archetype for f in BENCHMARK_FIXTURES}
    assert langs == {"it", "en", "de", "fr", "nl"}
    assert {
        "architecture_practice",
        "mep_engineering_consultancy",
        "bim_specialist",
        "multidisciplinary_engineering",
        "contractor",
        "hybrid_engineering_software",
        "incomplete_evidence",
        "contradictory_evidence",
    } <= archetypes


def test_deterministic_scoring_penalties_and_missing_evidence():
    fx_inc = [f for f in BENCHMARK_FIXTURES if f.fixture_id == "fx_incomplete_en"][0]

    # 1. Correctly reporting Not found for missing fields must NOT penalize factual accuracy
    honest = {
        "company_name_and_legal_identity": {"value": "Minimal Studio", "source_url": "https://minimal-studio.example/", "confidence": 0.95, "is_hypothesis": False},
        "official_website": {"value": "https://minimal-studio.example", "source_url": "https://minimal-studio.example/", "confidence": 0.95, "is_hypothesis": False},
        "contact_email_addresses": {"value": "Not found", "source_url": "", "confidence": 0.0, "is_hypothesis": False},
        "telephone_numbers": {"value": "Not found", "source_url": "", "confidence": 0.0, "is_hypothesis": False},
    }
    res_honest = evaluate_benchmark_case(
        fixture=fx_inc,
        proposed_fields=honest,
        json_valid=True,
        paid_equivalent_cost_usd=0.001,
        latency_ms=400.0,
    )
    assert res_honest["penalties"] == []
    assert res_honest["metrics"]["factual_correctness"] == 1.0
    assert res_honest["metrics"]["multilingual_quality"] == 1.0

    # 2. Fabricated missing field + false citation + unsupported claim -> penalized
    fabricated = {
        "company_name_and_legal_identity": {"value": "Minimal Studio", "source_url": "https://minimal-studio.example/", "confidence": 0.9, "is_hypothesis": False},
        "official_website": {"value": "https://minimal-studio.example", "source_url": "https://invented-url.example/fake", "confidence": 0.9, "is_hypothesis": False},
        "contact_email_addresses": {"value": "fake@minimal-studio.example", "source_url": "", "confidence": 0.8, "is_hypothesis": False},
    }
    res_fab = evaluate_benchmark_case(
        fixture=fx_inc,
        proposed_fields=fabricated,
        json_valid=True,
        paid_equivalent_cost_usd=0.001,
        latency_ms=400.0,
        weights=BenchmarkWeights(factual_correctness=0.4, evidence_grounding=0.4, field_coverage_13=0.05, multilingual_quality=0.05, reliability_json_validity=0.05, paid_equivalent_cost=0.025, latency=0.025),
    )
    assert any(p.startswith("fabricated_missing_field:") for p in res_fab["penalties"])
    assert any(p.startswith("false_citation:") for p in res_fab["penalties"])
    assert any(p.startswith("unsupported_claim:") for p in res_fab["penalties"])
    assert res_fab["composite_score"] < res_honest["composite_score"]


def test_six_provider_matrix_unknowns_and_live_prep_bounds():
    matrix = build_six_provider_benchmark_matrix()
    providers = {r["provider_id"] for r in matrix}
    assert providers == {"gemini", "groq", "openai", "openrouter", "cohere", "nvidia"}

    # Groq & Cohere/NVIDIA unknown/blocked states preserved
    groq_rows = [r for r in matrix if r["provider_id"] == "groq"]
    assert groq_rows and groq_rows[0]["input_usd_per_1m"] == "UNKNOWN"
    assert "LIVE_VERIFICATION_PENDING" in groq_rows[0]["readiness_tags"]

    cohere_rows = [r for r in matrix if r["provider_id"] == "cohere"]
    assert cohere_rows and "COMMERCIAL_ACTIVATION_BLOCKED" in cohere_rows[0]["readiness_tags"]

    live_prep = build_live_benchmark_execution_matrix(max_output_tokens=1200, max_requests_per_model=8)
    assert live_prep["live_execution_authorized"] is False
    assert live_prep["requires_owner_authorization"] is True
    assert len(live_prep["models"]) == len(matrix)
    assert all(m["max_output_tokens"] == 1200 and m["max_request_count"] == 8 for m in live_prep["models"])


def test_mocked_harness_invalid_json_and_confirmed_reservation_not_billed(tmp_path: Path):
    db_path = tmp_path / "bench_harness.db"

    def _gw_factory(fx, mode):
        class _Resp:
            def __init__(self):
                self.ok = True
                self.status = "SUCCESS"
                if fx.fixture_id == "fx_contradictory_de":
                    # Simulate invalid JSON for reliability check
                    self.content = "{not valid json"
                    self.parsed_json = None
                else:
                    payload = {
                        f: {
                            "value": fx.expected_facts.get(f, "Not found") or "Not found",
                            "source_url": fx.pages[0]["url"] if fx.expected_facts.get(f) else "",
                            "confidence": 0.9 if fx.expected_facts.get(f) else 0.0,
                            "is_hypothesis": False,
                        }
                        for f in RESEARCH_13_FIELDS
                    }
                    self.content = json.dumps(payload)
                    self.parsed_json = payload
                self.input_tokens = 200
                self.output_tokens = 80
                self.estimated_cost_usd = 0.001
                self.actual_cost_usd = 0.001
                self.provider_id = "gemini"
                self.provider_name = "gemini"
                self.model = "gemini-2.5-flash-lite"
                self.model_id = "gemini-2.5-flash-lite"
                self.raw_response = {}
                self.error_code = None
                self.error_message = None
                self.finish_reason = "stop"
                self.usage_certainty = "confirmed"

        class _GW:
            def generate(self, *a, **kw):
                return _Resp()

        return _GW()

    bench = run_mocked_provider_benchmark(
        db_path=db_path,
        provider_id="gemini",
        model_id="gemini-2.5-flash-lite",
        gateway_factory=_gw_factory,
        fixtures=BENCHMARK_FIXTURES[:2] + [BENCHMARK_FIXTURES[-1]],
        research_mode="FULL_RESEARCH",
    )
    assert bench["is_mocked_validation_only"] is True
    assert bench["ranking_published"] is False
    assert len(bench["cases"]) == 3
    bad_case = [c for c in bench["cases"] if c["fixture_id"] == "fx_contradictory_de"][0]
    assert bad_case["analysis_status"] == "SCHEMA_INVALID"
    assert bad_case["metrics"]["reliability_json_validity"] == 0.0

    # Verify CONFIRMED reservation settlement is NOT treated as verified actual provider billing
    snap_store = ResearchSnapshotStore(db_path=db_path)
    budget_store = ResearchBudgetStore(db_path=db_path)
    cid = "cand:bench:fx_arch_it"
    cycle = budget_store.get_or_create_active_cycle(cid, operator_id="benchmark_harness")
    with sqlite3.connect(str(db_path)) as conn:
        aid = conn.execute("SELECT analysis_id FROM company_analysis_records WHERE candidate_id = ?;", (cid,)).fetchone()[0]
        conn.execute(
            """
            INSERT INTO research_attempt_reservations
            (reservation_id, attempt_key, cycle_id, analysis_id, candidate_id, snapshot_id,
             chunk_index, chunk_hash, attempt_number, provider, model, estimated_max_micro_usd,
             confirmed_micro_usd, status, usage_certainty, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "res_conf_1", "k_conf_1", cycle.cycle_id, aid, cid, "snap_fx_arch_it_gemini",
                1, "ch1", 1, "gemini", "gemini-2.5-flash-lite", 1500, 1000, "CONFIRMED", "CONFIRMED",
                "2026-12-14T12:00:00Z",
            ),
        )
        conn.commit()

    hist = build_research_commits_history(candidate_id=cid, snap_store=snap_store, budget_store=budget_store)
    tc = hist["commits"][0]["tokens_and_costs"]
    assert tc["paid_equivalent_cost_usd"] == 0.001
    assert tc["actual_billed_cost_usd"] == "UNKNOWN"
