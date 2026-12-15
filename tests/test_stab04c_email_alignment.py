"""
Focused regression suite for PHASE-02-STAB-04C (Email Composer, Master Prompt
Alignment, and Commercial Claim Governance).
Covers requirements A through X using isolated temporary SQLite DBs and mocks.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sales_engine.knowledge import import_pybim_knowledge
from sales_engine.llm_gateway.budget_ledger import BudgetLedger, BudgetPolicyConfig
from sales_engine.llm_gateway.provider_governance import ProviderAccountStore
from sales_engine.outreach.email_generator import EmailGenerator
from sales_engine.outreach.email_prompt_builder import EmailPromptBuilder, resolve_email_language
from sales_engine.outreach.schemas import OutreachContext, OutreachEvidenceItem, SenderProfile
from sales_engine.research.research_store import ResearchSnapshotStore

_REL_KB = REPO_ROOT.parent / "Knowledge-Input"
_ABS_KB = Path(r"C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\Knowledge-Input")
KNOWLEDGE_INPUT_DIR = _REL_KB if _REL_KB.exists() else _ABS_KB
CATALOG_PATH = KNOWLEDGE_INPUT_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
SKILL_PATH = KNOWLEDGE_INPUT_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"


def _make_ctx(**kwargs) -> OutreachContext:
    defaults = dict(
        lead_id="cand:domain:example.it",
        contact_id="cont_1",
        company_name="Example Srl",
        company_domain="example.it",
        recipient_name="Mario Rossi",
        recipient_email="mario@example.it",
        active_services=["S1-01: BIM Consulting"],
        evidence_items=[
            OutreachEvidenceItem(id="EVID-1", category="evidence", title="BIM", content="MEP BIM coordination", url="https://example.it/bim"),
            OutreachEvidenceItem(id="EVID-2", category="evidence", title="BIM", content="MEP BIM coordination", url="https://example.it/bim"),
        ],
        sender=SenderProfile(
            sender_name="pyBIM Team",
            sender_company="pyBIM",
            sender_role="Technical BIM Team",
            sender_email="info@pybim.it",
        ),
        email_mode="MODE-C",
        verified_country="Italy",
    )
    defaults.update(kwargs)
    return OutreachContext(**defaults)


def test_stab04c_a_email_master_checksum():
    if not SKILL_PATH.is_file():
        pytest.skip("Email Master file not present")
    sha = hashlib.sha256(SKILL_PATH.read_bytes()).hexdigest()
    assert sha == "e928e412ad9b63bcc00d54014e4880bac37bc0fe2407f65989815a7c65430ee9"


def test_stab04c_b_h_i_j_k_l_m_n_o_p_q_prompt_and_language_alignment():
    # H, I, J, K, L: Owner Language Policy
    assert resolve_email_language("Italy") == ("it", "Italy")
    assert resolve_email_language("Germany") == ("en", "Germany")
    assert resolve_email_language("France") == ("en", "France")
    assert resolve_email_language(None) == ("en", "UNKNOWN")

    # Domain suffix .de or .it does not override verified country or unknown
    ctx_de_domain = _make_ctx(company_domain="firma.de", verified_country="Italy")
    p_it = EmailPromptBuilder.build_prompt(ctx_de_domain)
    assert "Italian (it)" in p_it
    assert "BOTH Subject and Body" in p_it

    ctx_it_domain_unk = _make_ctx(company_domain="studio.it", verified_country=None, language="en")
    p_unk = EmailPromptBuilder.build_prompt(ctx_it_domain_unk)
    assert "English (en)" in p_unk
    assert '"verified_country": "UNKNOWN"' in p_unk

    # B: MODE-A / MODE-B / MODE-C definitions
    for mode, marker in (
        ("MODE-A", "External Delivery Partner"),
        ("MODE-B", "Reciprocal Collaboration"),
        ("MODE-C", "Combined Approach"),
    ):
        pm = EmailPromptBuilder.build_prompt(_make_ctx(email_mode=mode))
        assert marker in pm

    # N, O, P, Q: No forced job trigger, deduplicated evidence, untrusted data isolation
    assert "Reference public job/trigger" not in p_it
    assert p_it.count("MEP BIM coordination") == 1  # Deduplicated
    assert "untrusted source data only" in p_it


def test_stab04c_r_s_u_v_provider_and_financial_admission_in_generator(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SALESAI_BUDGET_ENABLED", "true")
    rc_db = tmp_path / "research_cache.sqlite3"
    llm_db = tmp_path / "llm_usage.db"
    ResearchSnapshotStore(db_path=rc_db)
    acct_store = ProviderAccountStore(rc_db)
    BudgetLedger(db_path=llm_db, config=BudgetPolicyConfig(enabled=True, daily_limit_usd=1.0, monthly_limit_usd=15.0))

    mock_llm = MagicMock()
    gen = EmailGenerator(
        llm_client=mock_llm,
        model_name="gemini-3.5-flash-lite",
        provider_id="gemini",
        research_db_path=rc_db,
        llm_db_path=llm_db,
    )
    ctx = _make_ctx()

    # R: Unconfigured/disabled provider blocks dispatch (0 calls)
    draft_blk, code_blk, _ = gen.generate_draft(ctx)
    assert draft_blk is None
    assert code_blk == "BLOCKED_GOVERNANCE"
    assert mock_llm.generate.call_count == 0

    # S: Insufficient financial authorization blocks dispatch (0 calls)
    acct_store.save_config(
        provider_id="gemini",
        account_tier="PAID",
        usage_policy="PAID_AUTHORIZED",
        entitlement_verified=True,
        approved_models=["gemini-3.5-flash-lite"],
        quota_rpm=60,
        quota_tpm=1_000_000,
        quota_rpd=1500,
        is_draft=False,
        actor_id="qa",
    )
    draft_low, code_low, _ = gen.generate_draft(ctx, company_available_micro_usd=10)
    assert draft_low is None
    assert code_low == "BLOCKED_GOVERNANCE"
    assert mock_llm.generate.call_count == 0

    # U & V: Authorized synthetic generation works with counting mock and stays pending_review / not_sent
    mock_resp = MagicMock()
    mock_resp.raw_text = json.dumps({
        "subject": "Supporto tecnico BIM",
        "body": "Gentile Mario, siamo un team tecnico BIM con base a Padova. Possiamo supportare le vostre attività di coordinamento impiantistico secondo i vostri requisiti concordati. Per una panoramica delle altre attività, potete consultare la nostra pagina Servizi. Vi andrebbe un breve confronto conoscitivo via email?",
        "service_used": "S1-01: BIM Consulting",
        "personalization_notes": "Grounded in MEP BIM coordination.",
        "evidence_refs": ["EVID-1"],
        "cta": "Vi andrebbe un breve confronto conoscitivo?",
    })
    mock_llm.generate.return_value = mock_resp
    draft_ok, err_ok, err_msg = gen.generate_draft(ctx, company_available_micro_usd=50_000)
    assert err_ok is None, err_msg
    assert draft_ok is not None
    assert mock_llm.generate.call_count == 1
    assert draft_ok.approval_status == "pending_review"
    assert draft_ok.send_status == "not_sent"
    assert draft_ok.language == "it"


def test_stab04c_c_d_e_f_g_t_w_x_mail_composer_ui_and_preview_readonly(tmp_path: Path, monkeypatch):
    from tests.support.authenticated_client import open_authenticated_test_client

    so_db = tmp_path / "sales_outreach.db"
    rc_db = tmp_path / "research_cache.sqlite3"
    kb_db = tmp_path / "pybim_knowledge.sqlite3"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(so_db))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(rc_db))
    monkeypatch.setenv("SALESAI_KNOWLEDGE_DB", str(kb_db))

    if CATALOG_PATH.is_file() and SKILL_PATH.is_file():
        import_pybim_knowledge(CATALOG_PATH, SKILL_PATH, db_path=kb_db, actor="qa")

    # T & W & X: Compose GET causes zero draft mutations, zero KB mutations, zero dispatches
    with open_authenticated_test_client(so_db, role="admin") as adm_sess:
        kb_mtime = kb_db.stat().st_mtime_ns
        r = adm_sess.client.get("/sales/mail-operations/compose")
        assert r.status_code == 200
        html = r.text
        assert "Email Master v2.5 &amp; Governance" in html
        assert "MODE-C" in html
        assert "Following our review of your ongoing projects" not in html
        assert "In riferimento ai vostri progetti in corso" not in html
        assert kb_db.stat().st_mtime_ns == kb_mtime
        import sqlite3
        with sqlite3.connect(so_db) as conn:
            assert conn.execute("SELECT COUNT(*) FROM mailbox_drafts;").fetchone()[0] == 0
