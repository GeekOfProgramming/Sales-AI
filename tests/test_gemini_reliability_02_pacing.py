import json
from unittest.mock import MagicMock, patch
import pytest

from sales_engine.llm_gateway.contracts import LLMResponse
from sales_engine.llm_gateway.errors import LLMProviderUnavailableError
from sales_engine.research.company_analysis_service import (
    DEFAULT_GEMINI_INTER_CHUNK_DELAY_SECONDS,
    GEMINI_INTER_CHUNK_DELAY_ENV_VAR,
    execute_company_analysis,
    resolve_gemini_inter_chunk_delay,
)
from sales_engine.research.pricing_config import DEFAULT_GEMINI_MODEL
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore


def _valid_llm_response(chunk_idx: int) -> LLMResponse:
    payload = {
        "company_name": {"value": "Acme BIM Engineering SpA", "source_url": f"https://acme-bim.com/page-{chunk_idx}", "evidence_excerpt": "Acme BIM Engineering SpA", "confidence": 0.95, "is_hypothesis": False},
        "priority_level": {"value": "A", "source_url": f"https://acme-bim.com/page-{chunk_idx}", "evidence_excerpt": "Revit MEP modeling", "confidence": 0.9, "is_hypothesis": True},
        "priority_rationale": {"value": "Strong BIM fit", "source_url": f"https://acme-bim.com/page-{chunk_idx}", "evidence_excerpt": "Revit MEP modeling", "confidence": 0.9, "is_hypothesis": True},
        "legal_identity": {"value": "Not Found", "source_url": None, "evidence_excerpt": None, "confidence": 0.0, "is_hypothesis": False},
        "geographic_location": {"value": "Milan", "source_url": f"https://acme-bim.com/page-{chunk_idx}", "evidence_excerpt": "Milan", "confidence": 0.95, "is_hypothesis": False},
        "telephone_numbers": {"value": "Not Found", "source_url": None, "evidence_excerpt": None, "confidence": 0.0, "is_hypothesis": False},
        "business_activities": {"value": "Revit MEP modeling, clash detection", "source_url": f"https://acme-bim.com/page-{chunk_idx}", "evidence_excerpt": "Revit MEP modeling, clash detection", "confidence": 0.95, "is_hypothesis": False},
        "official_website": {"value": "https://acme-bim.com", "source_url": f"https://acme-bim.com/page-{chunk_idx}", "evidence_excerpt": "Acme BIM", "confidence": 0.95, "is_hypothesis": False},
        "responsible_person": {"value": "Not Found", "source_url": None, "evidence_excerpt": None, "confidence": 0.0, "is_hypothesis": False},
        "descriptions_and_notes": {"value": "Engineering firm", "source_url": f"https://acme-bim.com/page-{chunk_idx}", "evidence_excerpt": "Engineering firm", "confidence": 0.7, "is_hypothesis": False},
        "job_advertisement_links": {"value": "Not Found", "source_url": None, "evidence_excerpt": None, "confidence": 0.0, "is_hypothesis": False},
        "other_links_and_references": {"value": "Not Found", "source_url": None, "evidence_excerpt": None, "confidence": 0.0, "is_hypothesis": False},
        "contact_email_addresses": {"value": "Not Found", "source_url": None, "evidence_excerpt": None, "confidence": 0.0, "is_hypothesis": False},
    }
    return LLMResponse(
        task_id="company_research_13_field_extraction",
        request_id=f"req_{chunk_idx}",
        content=json.dumps(payload),
        parsed_json=payload,
        input_tokens=100,
        output_tokens=50,
        finish_reason="stop",
        provider="gemini",
        model=DEFAULT_GEMINI_MODEL,
    )


def _make_snapshot(tmp_path, num_pages: int = 3):
    db_file = tmp_path / "test_pacing.db"
    store = ResearchSnapshotStore(str(db_file))
    pages = []
    for i in range(1, num_pages + 1):
        pages.append(
            PageEvidence(
                snapshot_id="snap_pacing_test",
                evidence_id=f"EV_{i:02d}",
                requested_url=f"https://acme-bim.com/page-{i}",
                resolved_url=f"https://acme-bim.com/page-{i}",
                page_type="services" if i > 1 else "about",
                http_status=200,
                title=f"Page {i} Acme BIM",
                meta_description="Engineering firm",
                retrieval_status="FETCH_SUCCESS",
                cleaned_text=(
                    f"Acme BIM Engineering SpA in Milan. Page {i} technical text. "
                    f"Revit MEP modeling, clash detection. "
                ) * 140,
                content_sha256=f"hash_{i:02d}",
                retrieved_at="2026-12-08T10:00:00Z",
            )
        )
    snap = store.create_snapshot(
        candidate_id="cand:acme:pacing",
        canonical_domain="acme-bim.com",
        company_name="Acme BIM Engineering SpA",
        pages=pages,
        research_status="complete",
        snapshot_id="snap_pacing_test",
    )
    return store, snap


def test_01_default_pacing_between_live_gemini_chunks_and_no_extra_calls(tmp_path, monkeypatch):
    monkeypatch.delenv(GEMINI_INTER_CHUNK_DELAY_ENV_VAR, raising=False)
    store, snap = _make_snapshot(tmp_path, num_pages=3)

    gw = MagicMock()
    gw.generate.side_effect = [_valid_llm_response(1), _valid_llm_response(2), _valid_llm_response(3)]

    with patch("sales_engine.research.company_analysis_service.time.sleep") as mock_sleep:
        rec = execute_company_analysis(
            snapshot=snap,
            candidate_id="cand:acme:pacing",
            provider_id="gemini",
            snapshot_store=store,
            gateway_override=gw,
            chunk_size_chars=15_000,
        )

    assert rec.status == "SUCCESS"
    assert rec.chunks_count == 3
    assert rec.provider_calls_count == 3
    assert gw.generate.call_count == 3
    # 3 live chunks -> exactly 2 inter-chunk delays (between 1->2 and 2->3; none before 1 or after 3)
    assert mock_sleep.call_count == 2
    assert all(call.args == (DEFAULT_GEMINI_INTER_CHUNK_DELAY_SECONDS,) for call in mock_sleep.call_args_list)


def test_02_no_pacing_for_completed_checkpoints_and_partial_resume(tmp_path, monkeypatch):
    monkeypatch.setenv(GEMINI_INTER_CHUNK_DELAY_ENV_VAR, "2.5")
    store, snap = _make_snapshot(tmp_path, num_pages=4)

    # First run: chunk 1 & 2 succeed, chunk 3 fails with HTTP 503
    gw1 = MagicMock()
    gw1.generate.side_effect = [
        _valid_llm_response(1),
        _valid_llm_response(2),
        LLMProviderUnavailableError("HTTP 503 Overloaded", provider="gemini"),
    ]
    with patch("sales_engine.research.company_analysis_service.time.sleep") as mock_sleep1:
        rec1 = execute_company_analysis(
            snapshot=snap,
            candidate_id="cand:acme:pacing",
            provider_id="gemini",
            snapshot_store=store,
            gateway_override=gw1,
            chunk_size_chars=15_000,
        )

    assert rec1.status == "FAILED"
    assert rec1.provider_calls_count == 3
    # Delays before chunk 2 and chunk 3; no trailing sleep after chunk 3 fails
    assert [c.args[0] for c in mock_sleep1.call_args_list] == [2.5, 2.5]

    # Resume run: chunks 1 & 2 reused from COMPLETED checkpoints, chunks 3 & 4 run live
    gw2 = MagicMock()
    gw2.generate.side_effect = [_valid_llm_response(3), _valid_llm_response(4)]
    with patch("sales_engine.research.company_analysis_service.time.sleep") as mock_sleep2:
        rec2 = execute_company_analysis(
            snapshot=snap,
            candidate_id="cand:acme:pacing",
            provider_id="gemini",
            snapshot_store=store,
            gateway_override=gw2,
            chunk_size_chars=15_000,
        )

    assert rec2.status == "SUCCESS"
    assert rec2.provider_calls_count == 2
    assert gw2.generate.call_count == 2
    # No sleep for reused chunks 1 & 2, no sleep before first live chunk 3, 1 sleep between 3->4
    assert [c.args[0] for c in mock_sleep2.call_args_list] == [2.5]

    # Full replay when all 4 chunks are already COMPLETED: zero live calls, zero sleeps
    gw3 = MagicMock()
    with patch("sales_engine.research.company_analysis_service.time.sleep") as mock_sleep3:
        rec3 = execute_company_analysis(
            snapshot=snap,
            candidate_id="cand:acme:pacing",
            provider_id="gemini",
            snapshot_store=store,
            gateway_override=gw3,
            chunk_size_chars=15_000,
        )

    assert rec3.status == "SUCCESS"
    assert rec3.provider_calls_count == 0
    assert gw3.generate.call_count == 0
    assert mock_sleep3.call_count == 0


def test_03_zero_delay_disables_pacing_and_other_providers_unaffected(tmp_path, monkeypatch):
    store, snap = _make_snapshot(tmp_path, num_pages=3)

    # Zero-delay env config disables Gemini pacing
    monkeypatch.setenv(GEMINI_INTER_CHUNK_DELAY_ENV_VAR, "0")
    gw_zero = MagicMock()
    gw_zero.generate.side_effect = [_valid_llm_response(1), _valid_llm_response(2), _valid_llm_response(3)]
    with patch("sales_engine.research.company_analysis_service.time.sleep") as mock_sleep_zero:
        rec_zero = execute_company_analysis(
            snapshot=snap,
            candidate_id="cand:acme:pacing",
            provider_id="gemini",
            snapshot_store=store,
            gateway_override=gw_zero,
            chunk_size_chars=15_000,
        )
    assert rec_zero.status == "SUCCESS"
    assert gw_zero.generate.call_count == 3
    assert mock_sleep_zero.call_count == 0

    # Other provider (openai) unaffected even when Gemini delay > 0
    monkeypatch.setenv(GEMINI_INTER_CHUNK_DELAY_ENV_VAR, "3.0")
    gw_openai = MagicMock()
    gw_openai.generate.side_effect = [_valid_llm_response(1), _valid_llm_response(2), _valid_llm_response(3)]
    with patch("sales_engine.research.company_analysis_service.time.sleep") as mock_sleep_openai:
        rec_openai = execute_company_analysis(
            snapshot=snap,
            candidate_id="cand:acme:pacing",
            provider_id="openai",
            snapshot_store=store,
            gateway_override=gw_openai,
            chunk_size_chars=15_000,
        )
    assert rec_openai.status == "SUCCESS"
    assert gw_openai.generate.call_count == 3
    assert mock_sleep_openai.call_count == 0


def test_04_invalid_configuration_rejected(tmp_path, monkeypatch):
    for bad_val in ("-0.5", "abc", "nan", "inf", "-inf", "999"):
        monkeypatch.setenv(GEMINI_INTER_CHUNK_DELAY_ENV_VAR, bad_val)
        with pytest.raises(ValueError, match=GEMINI_INTER_CHUNK_DELAY_ENV_VAR):
            resolve_gemini_inter_chunk_delay()

    with pytest.raises(ValueError, match=GEMINI_INTER_CHUNK_DELAY_ENV_VAR):
        resolve_gemini_inter_chunk_delay(True)

    store, snap = _make_snapshot(tmp_path, num_pages=1)
    gw = MagicMock()
    monkeypatch.setenv(GEMINI_INTER_CHUNK_DELAY_ENV_VAR, "-1")
    with pytest.raises(ValueError, match=GEMINI_INTER_CHUNK_DELAY_ENV_VAR):
        execute_company_analysis(
            snapshot=snap,
            candidate_id="cand:acme:pacing",
            provider_id="gemini",
            snapshot_store=store,
            gateway_override=gw,
        )
    assert gw.generate.call_count == 0
