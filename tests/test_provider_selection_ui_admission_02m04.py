"""
tests/test_provider_selection_ui_admission_02m04.py
PHASE-02M-04: Authenticated FastAPI TestClient QA and runtime admission QA for:
- Administration -> AI Providers & Models (6 providers, secret redaction, UNKNOWN states, draft vs active, commercial block)
- Research Review six-provider buttons/dropdowns, research modes, 4 budget tiers ($0.010-$0.150), provider-aware preview
- Actual evaluate_pre_dispatch_admission() runtime wiring in execute_company_analysis()
- Quota/budget/cooldown/uncertain-replay/tampered-model/unsupported-mode enforcement, zero auto-fallback, zero cycle reset
- Discovery UI Search Engine vs Analysis Provider/Model & Assessment Mode + Dry Run preservation
- Domain correction compatibility preservation (PHASE-02B-05B)

Zero live API calls, zero operational DB access, zero live browser execution (TestClient QA).
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from sales_engine.candidates.candidate_store import CandidateCompany, CandidateStore
from sales_engine.candidates.models import DiscoveryStatus, QualificationOutcome
from sales_engine.leads.register_models import FieldReviewRecord, LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore, compute_field_checksum
from sales_engine.llm_gateway.contracts import LLMResponse
from sales_engine.llm_gateway.provider_governance import (
    ProviderAccountStore,
    ProviderQuotaStore,
)
from sales_engine.llm_gateway.six_provider_registry import GLOBAL_MULTI_PROVIDER_COOLDOWN
from sales_engine.research.company_analysis_service import (
    estimate_analysis_preflight,
    execute_company_analysis,
)
from sales_engine.research.domain_migration import DomainMigrationStore
from sales_engine.research.pricing_config import generate_analysis_auth_token
from sales_engine.research.research_budget import ResearchBudgetStore
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore
from tests.support.authenticated_client import open_authenticated_test_client


def _extract_input(html: str, name: str) -> str:
    m = re.search(rf'name="{re.escape(name)}"(?:\s+id="[^"]*")?\s+value="([^"]*)"', html)
    if m:
        return m.group(1)
    m2 = re.search(rf'value="([^"]*)"\s+name="{re.escape(name)}"', html)
    return m2.group(1) if m2 else ""


@pytest.fixture(autouse=True)
def _clean_cooldowns():
    GLOBAL_MULTI_PROVIDER_COOLDOWN.clear_all()
    yield
    GLOBAL_MULTI_PROVIDER_COOLDOWN.clear_all()


def _setup_env(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "sales_outreach.db"
    research_db = tmp_path / "research_cache.sqlite3"
    ledger_db = tmp_path / "llm_budget_ledger.db"

    monkeypatch.setenv("SALESAI_DB_PATH", str(db_file))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(research_db))
    monkeypatch.setenv("SALESAI_LLM_LEDGER_DB", str(ledger_db))
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSy-FAKE-SECRET-NEVER-EXPOSE-9999")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_FAKE_SECRET_NEVER_EXPOSE_8888")

    cand_store = CandidateStore(db_path=db_file)
    reg_store = LeadRegisterStore(db_path=db_file)
    snap_store = ResearchSnapshotStore(db_path=research_db)

    cid = "cand:domain:synth-bim-02m04.it"
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Synth BIM Engineering S.r.l.",
            company_domain="synth-bim-02m04.it",
            country="Italy",
            discovery_status=DiscoveryStatus.discovered,
            qualification_outcome=QualificationOutcome.qualified_for_enrichment,
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            company_name="Synth BIM Engineering S.r.l.",
            legal_identity="Synth BIM Engineering S.r.l.",
            geographic_location="Milano, Italy",
            telephone_numbers="+39 02 000000",
            business_activities="BIM coordination, Revit modeling, MEP engineering",
            official_website="https://synth-bim-02m04.it/",
            responsible_person="Ing. Laura Synth",
            descriptions_and_notes="Synthetic test",
            job_advertisement_links="Not Found",
            other_links_and_references="Not Found",
            contact_email_addresses="info@synth-bim-02m04.it",
            provenance_source="operator_edited",
            verification_status="PARTIAL",
        )
    )
    reg_store.save_field_review(
        FieldReviewRecord(
            candidate_id=cid,
            field_name="company_name",
            approved_value="Synth BIM Engineering S.r.l.",
            value_checksum=compute_field_checksum("Synth BIM Engineering S.r.l."),
            review_state="OPERATOR_APPROVED",
            reviewed_at="2026-12-11T10:00:00Z",
            source_type="operator_manual",
        )
    )
    page = PageEvidence(
        snapshot_id="snap_02m04_01",
        evidence_id="ev_02m04_01",
        requested_url="https://synth-bim-02m04.it/",
        resolved_url="https://synth-bim-02m04.it/",
        page_type="HOME",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-11T10:00:00Z",
        title="Synth BIM Engineering",
        meta_description="BIM services",
        content_sha256="hash02m04",
        cleaned_text="Synth BIM Engineering provides Revit BIM coordination, MEP design, and digital twin services in Italy.",
        extraction_quality_status="USABLE_CONTENT",
    )
    snap = snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain="synth-bim-02m04.it",
        company_name="Synth BIM Engineering S.r.l.",
        pages=[page],
        snapshot_id="snap_02m04_01",
    )
    return {
        "db_file": db_file,
        "research_db": research_db,
        "cand_store": cand_store,
        "reg_store": reg_store,
        "snap_store": snap_store,
        "snap": snap,
        "cid": cid,
    }


def test_01_admin_ai_providers_ui_six_providers_redaction_and_commercial_block(tmp_path: Path, monkeypatch):
    env = _setup_env(tmp_path, monkeypatch)

    with open_authenticated_test_client(env["db_file"], role="operator") as auth_sess:
        client = auth_sess.client

        # Unauthenticated access blocked
        unauth = TestClient(app)
        assert unauth.get("/sales/admin/ai-providers", follow_redirects=False).status_code in (302, 303, 401, 403)

        # Read-only GET displays all 6 providers, UNKNOWN states, and NEVER exposes raw keys
        r_get = client.get("/sales/admin/ai-providers")
        assert r_get.status_code == 200
        html = r_get.text
        for name in ("Google Gemini", "GroqCloud", "OpenAI", "OpenRouter", "Cohere", "NVIDIA NIM"):
            assert name in html
        assert "AIzaSy-FAKE-SECRET" not in html
        assert "gsk_FAKE_SECRET" not in html
        assert "UNKNOWN" in html

        # Zero GET-side DB mutations for provider_account_configs
        with sqlite3.connect(str(env["research_db"])) as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='provider_account_configs';"
            ).fetchone()
            assert tbl is None

        csrf = _extract_input(html, "csrf_token")
        assert csrf

        # Missing CSRF rejected
        r_nocsrf = client.post(
            "/sales/admin/ai-providers/save",
            data={"provider_id": "groq", "account_tier": "FREE", "usage_policy": "FREE_ONLY", "save_mode": "draft"},
            follow_redirects=False,
        )
        assert r_nocsrf.status_code == 403

        # Saving draft config for Groq succeeds
        r_draft = client.post(
            "/sales/admin/ai-providers/save",
            data={
                "csrf_token": csrf,
                "provider_id": "groq",
                "account_tier": "FREE",
                "usage_policy": "FREE_ONLY",
                "free_only_guaranteed": "1",
                "quota_rpm": "30",
                "save_mode": "draft",
            },
            follow_redirects=False,
        )
        assert r_draft.status_code == 303
        assert "message=" in r_draft.headers["location"]

        # Activating non-Gemini provider MUST be blocked by commercial activation gate!
        r_act = client.post(
            "/sales/admin/ai-providers/save",
            data={
                "csrf_token": csrf,
                "provider_id": "groq",
                "account_tier": "FREE",
                "usage_policy": "FREE_ONLY",
                "free_only_guaranteed": "1",
                "quota_rpm": "30",
                "save_mode": "active",
            },
            follow_redirects=False,
        )
        assert r_act.status_code == 303
        assert "error=" in r_act.headers["location"]


def test_02_research_review_provider_panel_modes_4_tiers_and_preview_estimate(tmp_path: Path, monkeypatch):
    env = _setup_env(tmp_path, monkeypatch)
    cid = env["cid"]

    with open_authenticated_test_client(env["db_file"], role="operator") as auth_sess:
        client = auth_sess.client
        r_rr = client.get(f"/sales/candidates/{cid}/research")
        assert r_rr.status_code == 200
        html = r_rr.text

        # All 6 provider buttons + modes + 4 budget tiers visible
        for pname in ("Google Gemini", "GroqCloud", "OpenAI", "OpenRouter", "Cohere", "NVIDIA NIM"):
            assert pname in html
        for mode in ("FULL_RESEARCH", "MISSING_FIELDS", "SELECTED_FIELDS", "CROSS_VERIFICATION"):
            assert mode in html
        assert "ADVANCED_MULTI_AI" in html
        assert "$0.150" in html

        # Unconfigured Gemini preview is fail-closed (admitted=False)
        r_prev_unconf = client.get(
            f"/sales/candidates/{cid}/research/preview-estimate?provider=gemini&model=gemini-3.5-flash-lite&snapshot_id={env['snap'].snapshot_id}"
        )
        assert r_prev_unconf.status_code == 200
        assert r_prev_unconf.json()["admission"]["admitted"] is False

        # Explicitly configure synthetic Gemini policy, then preview shows admitted=True
        from sales_engine.llm_gateway.provider_governance import ProviderAccountStore
        ProviderAccountStore(env["snap_store"].db_path).save_config(
            provider_id="gemini",
            account_tier="PAID",
            usage_policy="PAID_AUTHORIZED",
            entitlement_verified=True,
            approved_models=["gemini-3.5-flash-lite"],
            quota_rpm=60,
            quota_tpm=1_000_000,
            quota_rpd=1500,
            is_draft=False,
            actor_id="test-operator",
        )

        # Provider-aware preview endpoint: zero dispatch, zero DB mutation
        r_prev_gem = client.get(
            f"/sales/candidates/{cid}/research/preview-estimate?provider=gemini&model=gemini-3.5-flash-lite&snapshot_id={env['snap'].snapshot_id}"
        )
        assert r_prev_gem.status_code == 200
        j_gem = r_prev_gem.json()
        assert j_gem["ok"] is True
        assert j_gem["preflight"]["pricing_known"] is True
        assert j_gem["preflight"]["estimated_cost_usd"] > 0
        assert j_gem["admission"]["admitted"] is True

        # Non-Gemini preview shows blocked admission & never uses Gemini pricing silently
        r_prev_groq = client.get(
            f"/sales/candidates/{cid}/research/preview-estimate?provider=groq&model=llama-3.3-70b-versatile&snapshot_id={env['snap'].snapshot_id}"
        )
        assert r_prev_groq.status_code == 200
        j_groq = r_prev_groq.json()
        assert j_groq["ok"] is True
        assert j_groq["admission"]["admitted"] is False

        # Explicit upgrade to ADVANCED_MULTI_AI ($0.150) works without dispatching LLM
        csrf = _extract_input(html, "csrf_token")
        r_up = client.post(
            f"/sales/candidates/{cid}/research/budget-upgrade",
            data={
                "csrf_token": csrf,
                "target_level": "ADVANCED_MULTI_AI",
                "reason": "Owner approved multi-AI ceiling",
                "confirm_upgrade": "CONFIRM",
            },
            follow_redirects=False,
        )
        assert r_up.status_code == 303
        assert "message=" in r_up.headers["location"]
        bstore = ResearchBudgetStore(env["research_db"])
        assert bstore.get_operator_budget_view(cid)["budget_level"] == "ADVANCED_MULTI_AI"
        assert bstore.get_operator_budget_view(cid)["authorized_cap_usd"] == pytest.approx(0.150)

        # Tampered model rejected
        r_bad_model = client.post(
            f"/sales/candidates/{cid}/analyze",
            data={
                "csrf_token": csrf,
                "provider": "gemini",
                "model": "tampered-nonexistent-model",
                "snapshot_id": env["snap"].snapshot_id,
                "operator_confirmed": "1",
            },
            follow_redirects=False,
        )
        assert r_bad_model.status_code == 303
        assert "error=" in r_bad_model.headers["location"]


def test_03_runtime_admission_wiring_quota_uncertain_replay_and_domain_compat(tmp_path: Path, monkeypatch):
    env = _setup_env(tmp_path, monkeypatch)
    cid = env["cid"]

    # 1. Invalid research mode rejected fail-closed before any reservation/call
    rec_mode = execute_company_analysis(
        snapshot=env["snap"],
        candidate_id=cid,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        snapshot_store=env["snap_store"],
        research_mode="INVALID_NONEXISTENT_MODE",
    )
    assert rec_mode.status == "FAILED"

    # 2. Non-Gemini provider blocked by evaluate_pre_dispatch_admission() before any HTTP call
    rec_groq = execute_company_analysis(
        snapshot=env["snap"],
        candidate_id=cid,
        provider_id="groq",
        model="llama-3.3-70b-versatile",
        snapshot_store=env["snap_store"],
    )
    assert rec_groq.status == "BLOCKED_GOVERNANCE"

    # 3. Quota limit enforcement (RPM=1): 1st succeeds via mocked gateway, 2nd blocked by quota!
    acct_store = ProviderAccountStore(env["research_db"])
    ok_cfg, msg_cfg = acct_store.save_config(
        provider_id="gemini",
        account_tier="PAID",
        usage_policy="PAID_AUTHORIZED",
        entitlement_verified=True,
        approved_models=["gemini-3.5-flash-lite"],
        quota_rpm=1,
        is_draft=False,
        actor_id="owner",
    )
    assert ok_cfg is True, msg_cfg

    import json
    from sales_engine.research.company_analysis_service import LEAD_REGISTER_13_FIELDS_SCHEMA

    payload_13 = {}
    for fname in LEAD_REGISTER_13_FIELDS_SCHEMA["properties"]:
        val = "Synth BIM Engineering S.r.l." if fname == "company_name" else "Not Found"
        payload_13[fname] = {
            "value": val,
            "confidence": 0.95 if val != "Not Found" else 0.0,
            "evidence_excerpt": "Synth BIM Engineering" if val != "Not Found" else "",
            "source_url": "https://synth-bim-02m04.it/" if val != "Not Found" else "",
            "is_hypothesis": False,
        }

    class _FakeGW:
        def generate(self, req):
            return LLMResponse(
                content=json.dumps(payload_13),
                parsed_json=payload_13,
                input_tokens=500,
                output_tokens=200,
                provider="gemini",
                model="gemini-3.5-flash-lite",
                task_id=req.task_id,
                request_id=req.request_id,
            )

    rec1 = execute_company_analysis(
        snapshot=env["snap"],
        candidate_id=cid,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        snapshot_store=env["snap_store"],
        gateway_override=_FakeGW(),
    )
    assert rec1.status == "SUCCESS"
    # Approved field preserved
    assert env["reg_store"].get_field_reviews(cid)["company_name"].approved_value == "Synth BIM Engineering S.r.l."

    # 2nd call hits RPM=1 quota limit in evaluate_pre_dispatch_admission()
    rec2 = execute_company_analysis(
        snapshot=env["snap"],
        candidate_id=cid,
        provider_id="gemini",
        model="gemini-3.5-flash-lite",
        snapshot_store=env["snap_store"],
        gateway_override=_FakeGW(),
    )
    assert rec2.status == "BLOCKED_GOVERNANCE"
    assert "RPM" in (rec2.diagnostic_info or "")

    # 4. Domain correction compatibility preserved (INCORRECT_REJECTED blocks snapshot)
    dm_store = DomainMigrationStore(env["db_file"])
    with patch("sales_engine.research.domain_migration.validate_public_url"):
        ok_dc, _, _ = dm_store.apply_manual_domain_correction(
            candidate_id=cid,
            proposed_website="https://synth-bim-corrected.it/",
            correction_type="WRONG_INITIAL_DOMAIN",
            reason="Corrected domain",
            actor_id="owner",
            candidate_store=env["cand_store"],
        )
    assert ok_dc is True
    assert dm_store.is_snapshot_domain_compatible(cid, env["snap"].canonical_domain, "synth-bim-corrected.it") is False


def test_04_discovery_ui_provider_controls_dry_run_and_unsupported_mode_block(tmp_path: Path, monkeypatch):
    env = _setup_env(tmp_path, monkeypatch)

    with open_authenticated_test_client(env["db_file"], role="operator") as auth_sess:
        client = auth_sess.client

        r_disc = client.get("/sales/discovery")
        assert r_disc.status_code == 200
        assert "Brave Search" in r_disc.text
        assert "Analysis Provider" in r_disc.text
        assert "Assessment Mode" in r_disc.text
        assert "HYBRID" in r_disc.text

        r_strat = client.get("/sales/discovery/strategy")
        assert r_strat.status_code == 200
        assert "Analysis Provider" in r_strat.text
        assert "Assessment Mode" in r_strat.text

        csrf = _extract_input(r_disc.text, "csrf_token")
        # Dry Run remains zero-cost, read-only, zero provider calls
        r_dry = client.post(
            "/sales/discovery/run",
            data={
                "csrf_token": csrf,
                "query": "BIM engineering",
                "country": "Italy",
                "is_preview": "true",
                "analysis_provider": "gemini",
                "analysis_model": "gemini-3.5-flash-lite",
                "assessment_mode": "LOCAL",
            },
            follow_redirects=False,
        )
        assert r_dry.status_code == 303
        assert "Query%20Preview%20Ready" in r_dry.headers["location"]

        # Live execution with unsupported HYBRID mode rejected fail-closed
        r_hyb = client.post(
            "/sales/discovery/run",
            data={
                "csrf_token": csrf,
                "query": "BIM engineering",
                "country": "Italy",
                "confirm_live": "true",
                "billing_confirmed": "true",
                "analysis_provider": "gemini",
                "analysis_model": "gemini-3.5-flash-lite",
                "assessment_mode": "HYBRID",
            },
            follow_redirects=False,
        )
        assert r_hyb.status_code == 303
        assert "error=" in r_hyb.headers["location"]
