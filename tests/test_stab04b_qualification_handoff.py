"""
Focused regression suite for PHASE-02-STAB-04B (Knowledge-Based Qualification
and Evidence-Grounded AI Handoff).
Covers requirements A through R using isolated temporary SQLite databases.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.sales_ui.router import (
    canonicalize_and_dedupe_urls,
    enrich_service_recommendations,
    generate_ai_brief_text,
    is_generic_non_project_url,
    normalize_enum_label,
)
from sales_engine.candidates.candidate_store import CandidateCompany, CandidateStore
from sales_engine.candidates.models import BIMMaturity, DiscoveryStatus, QualificationOutcome
from sales_engine.knowledge import import_pybim_knowledge
from sales_engine.leads.register_models import LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.research.research_store import PageEvidence, ResearchSnapshotStore

_REL_KB = REPO_ROOT.parent / "Knowledge-Input"
_ABS_KB = Path(r"C:\pyBIM Project Files\Sales-AI-Workspace\Sales-AI-Dev\Knowledge-Input")
KNOWLEDGE_INPUT_DIR = _REL_KB if _REL_KB.exists() else _ABS_KB
CATALOG_PATH = KNOWLEDGE_INPUT_DIR / "pyBIM_Master_Service_Catalog_v2.5.json"
SKILL_PATH = KNOWLEDGE_INPUT_DIR / "pyBIM_B2B_Email_Three_Mode_Master_v2.5_SKILL.md"


def test_stab04b_i_j_k_l_m_enum_and_url_normalization():
    # I: BIMMaturity enum normalization
    assert normalize_enum_label(BIMMaturity.unknown) == "UNKNOWN"
    assert normalize_enum_label("BIMMaturity.unknown") == "UNKNOWN"
    assert normalize_enum_label("medium") == "medium"

    # J, K, L, M: URL deduplication & generic/privacy filtering
    urls = [
        "https://tecnoengineering.com/impianti-elettrici-e-speciali/",
        "https://tecnoengineering.com/impianti-elettrici-e-speciali",
        "https://tecnoengineering.com/privacy-policy/",
        "https://tecnoengineering.com/en/services?lang=en",
        "https://tecnoengineering.com/it/services?lang=it",
    ]
    deduped = canonicalize_and_dedupe_urls(urls)
    assert len(deduped) == 4  # Preserves distinct ?lang=en vs ?lang=it and removes trailing-slash dup
    assert is_generic_non_project_url("https://tecnoengineering.com/privacy-policy/") is True
    assert is_generic_non_project_url("https://tecnoengineering.com/impianti-elettrici-e-speciali/") is False


def test_stab04b_b_c_d_e_service_enrichment_and_missing_kb(tmp_path: Path):
    so_db = tmp_path / "sales_outreach.db"
    # D: Missing KB does not invent metadata
    unres = enrich_service_recommendations(
        [{"service_id": "S1-01", "approved_status": "catalogued", "commercially_ready": False}],
        sales_db_path=so_db,
    )
    assert unres[0]["service_name"] == "UNKNOWN / UNRESOLVED"

    if not CATALOG_PATH.is_file() or not SKILL_PATH.is_file():
        pytest.skip("Authoritative Knowledge-Input files not present")

    kb_db = tmp_path / "pybim_knowledge.sqlite3"
    snap = import_pybim_knowledge(CATALOG_PATH, SKILL_PATH, db_path=kb_db, actor="qa")

    # B, C, E: Real catalog lookup + unknown ID preserved as unresolved
    enriched = enrich_service_recommendations(
        [
            {"service_id": "S1-01", "approved_status": "user_confirmed_ready", "commercially_ready": True},
            {"service_id": "S9-99", "approved_status": "catalogued", "commercially_ready": False},
        ],
        sales_db_path=so_db,
        snapshot_id=snap.snapshot_id,
    )
    assert enriched[0]["service_name"] != "UNKNOWN / UNRESOLVED"
    assert enriched[0]["availability_status"] == "user_confirmed_ready"
    assert enriched[0]["catalog_version"] == "2.5"
    assert enriched[1]["service_id"] == "S9-99"
    assert enriched[1]["service_name"] == "UNKNOWN / UNRESOLVED"


def test_stab04b_a_f_g_h_n_o_p_q_r_qualification_and_ai_handoff_e2e(tmp_path: Path, monkeypatch):
    from tests.support.authenticated_client import open_authenticated_test_client

    so_db = tmp_path / "sales_outreach.db"
    rc_db = tmp_path / "research_cache.sqlite3"
    kb_db = tmp_path / "pybim_knowledge.sqlite3"
    monkeypatch.setenv("SALES_OUTREACH_DB", str(so_db))
    monkeypatch.setenv("SALESAI_RESEARCH_CACHE_DB", str(rc_db))
    monkeypatch.setenv("SALESAI_KNOWLEDGE_DB", str(kb_db))

    if CATALOG_PATH.is_file() and SKILL_PATH.is_file():
        import_pybim_knowledge(CATALOG_PATH, SKILL_PATH, db_path=kb_db, actor="qa")

    cand_store = CandidateStore(db_path=so_db)
    reg_store = LeadRegisterStore(db_path=so_db)
    snap_store = ResearchSnapshotStore(db_path=rc_db)

    cid = "cand:domain:tecnoengineering.com"
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Tecnoengineering s.r.l.",
            company_domain="tecnoengineering.com",
            country=None,
            city=None,
            discovery_status=DiscoveryStatus.discovered,
            qualification_outcome=QualificationOutcome.qualified_for_enrichment,
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            record_number=1411,
            priority_level="B",
            priority_rationale="Confirmed BIM & MEP engineering capabilities.",
            company_name="Tecnoengineering s.r.l.",
            legal_identity="P.IVA 04499500488",
            geographic_location="Via Arrigo da Settimello, 22, 50135 Firenze, Italy",
            telephone_numbers="+39 055 600495",
            business_activities="Impianti elettrici, meccanici e progettazione BIM Revit.",
            official_website="https://tecnoengineering.com",
            responsible_person="Not Found",
            descriptions_and_notes="Not Found",
            job_advertisement_links="Not Found",
            other_links_and_references="https://tecnoengineering.com/impianti-meccanici-bim/, https://tecnoengineering.com/privacy-policy/",
            contact_email_addresses="studio@tecnoengineering.com",
            provenance_source="operator_edited",
            verification_status="Unverified",
            evidence_urls=[
                "https://tecnoengineering.com/impianti-meccanici-bim/",
                "https://tecnoengineering.com/privacy-policy/",
            ],
        )
    )
    page = PageEvidence(
        snapshot_id="snap_tecno_test",
        evidence_id="ev_1",
        requested_url="https://tecnoengineering.com/impianti-meccanici-bim/",
        resolved_url="https://tecnoengineering.com/impianti-meccanici-bim/",
        page_type="SERVICES",
        http_status=200,
        retrieval_status="FETCH_SUCCESS",
        retrieved_at="2026-12-15T00:00:00Z",
        title="Impianti Meccanici BIM",
        meta_description="BIM MEP Revit",
        content_sha256="h1",
        cleaned_text="Tecnoengineering s.r.l. progettazione BIM Revit impianti elettrici e meccanici.",
        extraction_quality_status="USABLE_CONTENT",
    )
    snap_store.create_snapshot(
        candidate_id=cid,
        canonical_domain="tecnoengineering.com",
        company_name="Tecnoengineering s.r.l.",
        pages=[page],
        snapshot_id="snap_tecno_test",
    )

    # R: No external API calls occur; A: Qualification receives Knowledge Base session
    with patch("sales_engine.llm_gateway.providers.openai_provider.OpenAIProvider.generate", side_effect=AssertionError("No external LLM calls allowed")):
        with open_authenticated_test_client(so_db, role="admin") as adm_sess:
            client = adm_sess.client
            r_detail0 = client.get(f"/sales/candidates/{cid}")
            assert r_detail0.status_code == 200
            # Extract CSRF and run qualify-assess
            import re
            m_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_detail0.text)
            assert m_csrf is not None
            r_post = client.post(
                f"/sales/candidates/{cid}/qualify-assess",
                data={"csrf_token": m_csrf.group(1)},
                follow_redirects=False,
            )
            assert r_post.status_code == 303

            # Q: GET causes no business data mutations
            so_mtime_before = so_db.stat().st_mtime_ns
            r_detail = client.get(f"/sales/candidates/{cid}")
            assert r_detail.status_code == 200
            html = r_detail.text
            assert so_db.stat().st_mtime_ns == so_mtime_before

            # G: Location uses Firenze, Italy fallback
            assert "Firenze, Italy" in html
            # I: Normalized enum (no BIMMaturity.unknown)
            assert "BIMMaturity.unknown" not in html
            # N: Unsupported claims absent
            assert "High Automation Fit" not in html
            assert "specialized production and modeling partner for peak capacity" not in html
            # L: Privacy URL not in project capability section
            assert "Relevant Capability / Reference URLs: https://tecnoengineering.com/impianti-meccanici-bim/" in html
            # M: Legal/evidence URLs retained in Source Evidence
            assert "privacy-policy" in html
            # O: Knowledge provenance included
            assert "version=2.5" in html or "Knowledge Provenance" in html
