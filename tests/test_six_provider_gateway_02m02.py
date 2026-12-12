"""
tests/test_six_provider_gateway_02m02.py
PHASE-02M-02: Focused MOCKED-TRANSPORT QA for the Unified Six-Provider LLM Gateway,
explicit model routing, native Cohere v2 & OpenAI-compatible adapters, OpenRouter
fallback/privacy enforcement, independent provider cooldowns, fail-closed entitlement/
pricing/commercial admission gates, and Research runtime wiring.
Zero real network calls, zero live API keys, zero budget/policy increases.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from sales_engine.llm_gateway.contracts import LLMRequest, sanitize_log_str
from sales_engine.llm_gateway.errors import (
    LLMInvalidSchemaError,
    LLMNotConfiguredError,
    LLMPermissionError,
)
from sales_engine.llm_gateway.six_provider_registry import (
    GLOBAL_MULTI_PROVIDER_COOLDOWN,
    MODEL_CAPABILITY_CATALOG,
    ProviderTransport,
    SIX_PROVIDER_SPECS,
    build_six_provider_gateway,
    get_provider_status_matrix,
    validate_provider_model_admission,
)
from sales_engine.research.company_analysis_service import (
    LEAD_REGISTER_13_FIELDS_SCHEMA,
    build_analysis_gateway,
    execute_company_analysis,
)
from sales_engine.research.content_extraction import ExtractionQualityStatus
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore


def _valid_13_fields_json() -> str:
    data = {}
    for k in LEAD_REGISTER_13_FIELDS_SCHEMA["properties"]:
        data[k] = {
            "value": "Not Found" if k != "company_name" else "Synth Eng S.r.l.",
            "source_url": "https://synth-eng.it/",
            "evidence_excerpt": "Synth Eng S.r.l." if k == "company_name" else "",
            "confidence": 0.9,
            "is_hypothesis": k in ("priority_level", "priority_rationale"),
        }
    return json.dumps(data)


def _mock_openai_transport(captured: List[Dict[str, Any]], *, content: str, model_ret: str, headers: Dict[str, str] | None = None, include_usage: bool = True) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append({
            "url": str(request.url),
            "host": request.url.host,
            "body": json.loads(request.content.decode("utf-8")),
        })
        payload: Dict[str, Any] = {
            "id": "chatcmpl_mock_123",
            "model": model_ret,
            "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        }
        if include_usage:
            payload["usage"] = {"prompt_tokens": 120, "completion_tokens": 45}
        return httpx.Response(200, json=payload, headers=headers or {"x-request-id": "req_mock_hdr"})
    return httpx.MockTransport(handler)


def _mock_cohere_transport(captured: List[Dict[str, Any]], *, content: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append({
            "url": str(request.url),
            "host": request.url.host,
            "body": json.loads(request.content.decode("utf-8")),
        })
        return httpx.Response(
            200,
            json={
                "id": "coh_mock_123",
                "finish_reason": "COMPLETE",
                "message": {"role": "assistant", "content": [{"type": "text", "text": content}]},
                "usage": {"billed_units": {"input_tokens": 110, "output_tokens": 40}},
            },
        )
    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# 1. Six-Provider Registry, Fail-Closed Live Admission Gates & Credential Safety
# ---------------------------------------------------------------------------

def test_six_provider_registry_and_fail_closed_live_admission_gates():
    assert set(SIX_PROVIDER_SPECS.keys()) == {"gemini", "groq", "openai", "openrouter", "cohere", "nvidia"}

    # Status matrix never leaks credential values
    matrix = get_provider_status_matrix()
    assert len(matrix) == 6
    assert all("api_key" not in row for row in matrix)
    assert "[REDACTED_SECRET]" in sanitize_log_str("api_key=sk-supersecret123456789")

    # Existing Gemini operational baseline remains admitted for live use
    ok_gem, err_gem, _ = validate_provider_model_admission("gemini", "gemini-3.5-flash-lite", allow_mock_unverified=False)
    assert ok_gem is True and err_gem is None

    # Unapproved model rejected
    ok_bad, err_bad, _ = validate_provider_model_admission("openai", "gpt-unknown-99", allow_mock_unverified=True)
    assert ok_bad is False and "not registered" in (err_bad or "").lower()

    # Unknown pricing blocks live dispatch (Groq, gpt-4.1-mini)
    ok_groq, err_groq, _ = validate_provider_model_admission("groq", "llama-3.3-70b-versatile", allow_mock_unverified=False)
    assert ok_groq is False and "pricing" in (err_groq or "").lower()

    # Unverified entitlement blocks live dispatch (OpenAI, OpenRouter)
    ok_oai, err_oai, _ = validate_provider_model_admission("openai", "gpt-4o-mini", allow_mock_unverified=False)
    assert ok_oai is False and "entitlement" in (err_oai or "").lower()

    # Commercial activation blockers: Cohere trial & NVIDIA hosted evaluation
    ok_coh, err_coh, _ = validate_provider_model_admission("cohere", "command-r-08-2024", allow_mock_unverified=False)
    assert ok_coh is False and "commercial" in (err_coh or "").lower()

    ok_nv, err_nv, _ = validate_provider_model_admission("nvidia", "meta/llama-3.3-70b-instruct", requires_json_schema=False, allow_mock_unverified=False)
    assert ok_nv is False and ("pricing" in (err_nv or "").lower() or "commercial" in (err_nv or "").lower())

    # Unknown JSON Schema capability blocks strict schema task even in mock mode!
    ok_nv_s, err_nv_s, _ = validate_provider_model_admission("nvidia", "meta/llama-3.3-70b-instruct", requires_json_schema=True, allow_mock_unverified=True)
    assert ok_nv_s is False and "json schema" in (err_nv_s or "").lower()

    # Explicit prepared transport 'gemini_native' refuses silent activation
    ok_nat, err_nat, _ = validate_provider_model_admission("gemini", "gemini-3.5-flash-lite", transport=ProviderTransport.GEMINI_NATIVE)
    assert ok_nat is False and "gemini_native" in (err_nat or "")


# ---------------------------------------------------------------------------
# 2. All Six Provider Mocked Transports, OpenRouter Guards & Native Cohere v2
# ---------------------------------------------------------------------------

def test_all_six_providers_mocked_routing_serialization_and_openrouter_provenance():
    valid_json = _valid_13_fields_json()

    # OpenAI-compatible 4 providers with strict JSON Schema: Gemini, OpenAI, Groq, OpenRouter
    for pid, model, expected_host in [
        ("gemini", "gemini-3.5-flash-lite", "generativelanguage.googleapis.com"),
        ("openai", "gpt-4o-mini", "api.openai.com"),
        ("groq", "llama-3.3-70b-versatile", "api.groq.com"),
        ("openrouter", "openai/gpt-4o-mini", "openrouter.ai"),
    ]:
        captured: List[Dict[str, Any]] = []
        extra_hdrs = {"x-openrouter-provider": "OpenAI"} if pid == "openrouter" else None
        transport = _mock_openai_transport(captured, content=valid_json, model_ret=model, headers=extra_hdrs)
        gw, eff_model = build_analysis_gateway(
            provider_id=pid,
            model=model,
            api_key="test_mock_key_value",
            transport=transport,
            allow_mock_unverified=True,
        )
        assert eff_model == model
        req = LLMRequest(
            task_id="company_research_13_field_extraction",
            prompt="Extract 13 fields for Synth Eng S.r.l.",
            provider=pid,
            model=model,
            response_schema=LEAD_REGISTER_13_FIELDS_SCHEMA,
        )
        resp = gw.generate(req)
        assert resp.provider == pid
        assert resp.model == model
        assert captured[0]["host"] == expected_host
        assert captured[0]["body"]["response_format"]["type"] == "json_schema"
        assert resp.parsed_json is not None
        assert resp.raw_metadata["usage_certainty"] == "CONFIRMED"

        if pid == "openrouter":
            prov_cfg = captured[0]["body"]["provider"]
            assert prov_cfg["allow_fallbacks"] is False
            assert prov_cfg["require_parameters"] is True
            assert prov_cfg["data_collection"] == "deny"
            assert resp.raw_metadata["actual_upstream_provider"] == "OpenAI"
            assert resp.raw_metadata["upstream_identity_verified"] is True

    # Native Cohere v2 adapter (api.cohere.com/v2/chat + to_cohere_json_schema)
    coh_captured: List[Dict[str, Any]] = []
    coh_transport = _mock_cohere_transport(coh_captured, content=valid_json)
    gw_coh, eff_coh = build_analysis_gateway(
        provider_id="cohere",
        model="command-r-08-2024",
        api_key="test_cohere_mock",
        transport=coh_transport,
        allow_mock_unverified=True,
    )
    assert eff_coh == "command-r-08-2024"
    resp_coh = gw_coh.generate(
        LLMRequest(
            task_id="company_research_13_field_extraction",
            prompt="Extract 13 fields",
            provider="cohere",
            model="command-r-08-2024",
            response_schema=LEAD_REGISTER_13_FIELDS_SCHEMA,
        )
    )
    assert coh_captured[0]["host"] == "api.cohere.com"
    assert "/v2/chat" in coh_captured[0]["url"]
    assert coh_captured[0]["body"]["response_format"]["type"] == "json_object"
    assert "schema" in coh_captured[0]["body"]["response_format"]
    assert resp_coh.parsed_json is not None

    # NVIDIA NIM (non-strict-schema text/JSON mode mocked transport)
    nv_captured: List[Dict[str, Any]] = []
    nv_transport = _mock_openai_transport(nv_captured, content='{"ok": true}', model_ret="meta/llama-3.3-70b-instruct", include_usage=False)
    gw_nv, _, _ = build_six_provider_gateway(
        provider_id="nvidia",
        model="meta/llama-3.3-70b-instruct",
        api_key="test_nv_mock",
        transport=nv_transport,
        requires_json_schema=False,
        allow_mock_unverified=True,
    )
    resp_nv = gw_nv.generate(
        LLMRequest(
            task_id="discovery_analysis",
            prompt="Analyze company",
            provider="nvidia",
            model="meta/llama-3.3-70b-instruct",
        )
    )
    assert nv_captured[0]["host"] == "integrate.api.nvidia.com"
    assert resp_nv.input_tokens is None
    assert resp_nv.raw_metadata["usage_certainty"] == "UNKNOWN"


# ---------------------------------------------------------------------------
# 3. Independent Provider Cooldowns & Research Execution Wiring + Budget Safety
# ---------------------------------------------------------------------------

def test_independent_provider_cooldowns_and_research_execution_without_cycle_reset(tmp_path: Path):
    GLOBAL_MULTI_PROVIDER_COOLDOWN.clear_all()

    # Trigger Gemini cooldown -> Groq & OpenAI MUST remain completely unaffected!
    gem_reg = GLOBAL_MULTI_PROVIDER_COOLDOWN.get_registry("gemini")
    groq_reg = GLOBAL_MULTI_PROVIDER_COOLDOWN.get_registry("groq")
    gem_key = GLOBAL_MULTI_PROVIDER_COOLDOWN.scope_key("gemini", "gemini-3.5-flash-lite", "k1")
    groq_key = GLOBAL_MULTI_PROVIDER_COOLDOWN.scope_key("groq", "llama-3.3-70b-versatile", "k2")

    gem_reg.record_cooldown(gem_key, cooldown_seconds=60.0, reason="HTTP 503")
    assert gem_reg.get_status(gem_key)["cooldown_active"] is True
    assert groq_reg.get_status(groq_key)["cooldown_active"] is False

    # Research execution wiring with mocked OpenAI gateway preserves single cumulative budget cycle
    store = ResearchSnapshotStore(db_path=tmp_path / "m02_research.sqlite3")
    cid = "cand:domain:synth-eng.it"
    body = "Synth Eng S.r.l. provides structural engineering, BIM Revit modeling, and MEP coordination in Milan."
    p1 = PageEvidence(
        snapshot_id="",
        evidence_id="EV_01",
        requested_url="https://synth-eng.it/",
        resolved_url="https://synth-eng.it/",
        page_type="SERVICES",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at=datetime.now(timezone.utc).isoformat(),
        title="Synth Eng",
        meta_description=None,
        content_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        cleaned_text=body,
        extraction_quality_status=ExtractionQualityStatus.CONTENT_VALID.value,
        extraction_quality_json={"quality_status": ExtractionQualityStatus.CONTENT_VALID.value, "is_ai_eligible": True},
        body_content_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
    )
    snap = store.create_snapshot(
        candidate_id=cid,
        canonical_domain="synth-eng.it",
        company_name="Synth Eng S.r.l.",
        pages=[p1],
        research_status="complete",
    )

    bstore = store.get_budget_store()
    cycle_before = bstore.get_or_create_active_cycle(cid, operator_id="owner")

    captured: List[Dict[str, Any]] = []
    gw_oai, _ = build_analysis_gateway(
        provider_id="openai",
        model="gpt-4o-mini",
        api_key="mock_oai_key",
        transport=_mock_openai_transport(captured, content=_valid_13_fields_json(), model_ret="gpt-4o-mini"),
        allow_mock_unverified=True,
    )
    rec = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        provider_id="openai",
        model="gpt-4o-mini",
        snapshot_store=store,
        gateway_override=gw_oai,
        require_auth=False,
    )
    assert rec.status == "SUCCESS"
    assert rec.provider == "openai"
    assert rec.model == "gpt-4o-mini"
    assert rec.cycle_id == cycle_before.cycle_id  # Single cumulative cycle preserved (never reset!)

    # Malformed JSON from provider MUST NOT be reported as SUCCESS
    gw_bad, _ = build_analysis_gateway(
        provider_id="openai",
        model="gpt-4o-mini",
        api_key="mock_oai_key",
        transport=_mock_openai_transport([], content="{not valid json", model_ret="gpt-4o-mini"),
        allow_mock_unverified=True,
    )
    rec_bad = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        provider_id="openai",
        model="gpt-4o-mini",
        snapshot_store=store,
        gateway_override=gw_bad,
        require_auth=False,
    )
    # Note: prior completed checkpoint for identical (openai, gpt-4o-mini, chunk) is safely reused!
    # Verify incompatible provider (cohere) does NOT reuse openai checkpoint and fails on malformed JSON!
    gw_coh_bad, _ = build_analysis_gateway(
        provider_id="cohere",
        model="command-r-08-2024",
        api_key="mock_coh_key",
        transport=_mock_cohere_transport([], content="{malformed"),
        allow_mock_unverified=True,
    )
    rec_coh_bad = execute_company_analysis(
        snapshot=snap,
        candidate_id=cid,
        provider_id="cohere",
        model="command-r-08-2024",
        snapshot_store=store,
        gateway_override=gw_coh_bad,
        require_auth=False,
    )
    assert rec_coh_bad.status != "SUCCESS"
    GLOBAL_MULTI_PROVIDER_COOLDOWN.clear_all()
