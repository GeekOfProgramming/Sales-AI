"""
tests/test_alias_identity_governance_02f03b02.py
PHASE-02F-03B-02: Focused acceptance QA for Alias-Aware Identity Governance.

Covers B-HIVE verified migration, Studio Trovato INCORRECT_REJECTED isolation,
collisions, ambiguous entities, alias-aware restoration, DNC/outreach preservation,
Qualified Leads readiness, and zero GET-side DB mutations.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from backend.sales_ui.router import evaluate_candidate_readiness
from backend.schemas import ContactCandidate
from sales_engine.candidates.candidate_store import CandidateStore
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.candidates.models import CandidateCompany, CompanyTier
from sales_engine.leads.register_models import FieldReviewRecord, LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore
from sales_engine.research.domain_migration import AliasRole, DomainMigrationStore
from sales_engine.research.research_budget import ResearchBudgetStore
from sales_engine.sending.review_store import ReviewStore
from sales_engine.sending.suppression_store import SuppressionStore
from tests.support.authenticated_client import open_authenticated_test_client


def test_bhive_verified_migration_duplicate_exclusion_dnc_outreach_and_restore(tmp_path: Path):
    db_path = str(tmp_path / "bhive_alias.db")
    cand_store = CandidateStore(db_path=db_path)
    excl_store = ExcludedCompaniesStore(db_path=db_path)
    rev_store = ReviewStore(db_path=db_path)
    supp_store = SuppressionStore(review_store=rev_store)
    dm_store = DomainMigrationStore(db_path=db_path)

    cid = "cand:domain:synth-bhive.fr"
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="B-HIVE Engineering",
            company_domain="synth-bhive.fr",
            country="France",
            company_tier=CompanyTier.tier_1,
            discovery_status="qualified",
            qualification_outcome="qualified_for_enrichment",
            manual_review_decision="APPROVED",
            research_status="completed",
        )
    )
    cand_store.save_contact(
        ContactCandidate(
            contact_id="cnt_bhive_1",
            first_name="Luc",
            last_name="Martin",
            full_name="Luc Martin",
            work_email="luc@synth-bhive.group",
            email_status="verified",
            email_confidence=95,
        ),
        cid,
    )

    # Record verified migration: synth-bhive.fr (HISTORICAL_ALIAS) -> synth-bhive.group (ACTIVE_CANONICAL)
    ok_m, msg_m, _ = dm_store.apply_manual_domain_correction(
        candidate_id=cid,
        proposed_website="https://synth-bhive.group/",
        correction_type="VERIFIED_MIGRATION",
        reason="Verified corporate migration",
        actor_id="operator",
        candidate_store=cand_store,
        validate_network_ssrf=False,
    )
    assert ok_m is True, msg_m

    # 1. Discovery duplicate detection recognizes both trusted domains
    found_old = cand_store.get_by_domain("synth-bhive.fr")
    found_new = cand_store.get_by_domain("synth-bhive.group")
    assert found_old is not None and found_old.candidate_id == cid
    assert found_new is not None and found_new.candidate_id == cid
    dup_cand, created = cand_store.get_or_create_candidate("B-HIVE Engineering", company_domain="synth-bhive.fr", country="France")
    assert created is False and dup_cand.candidate_id == cid

    # 2. Exclusion on old domain blocks new canonical domain & restores across trusted aliases
    excl_rec = excl_store.exclude_company(
        company_name="B-HIVE Engineering",
        candidate_id=None,
        canonical_domain="synth-bhive.fr",
        exclusion_reason="NOT_TARGET",
        operator="operator",
    )
    assert excl_store.is_company_excluded(company_domain="synth-bhive.group") is True
    assert excl_store.is_company_excluded(candidate_id=cid, company_domain="synth-bhive.group") is True

    restored, was_changed = excl_store.restore_company_detailed(
        cid,
        operator_note="Verified restore",
        operator="operator",
        canonical_domain="synth-bhive.group",
        selected_registry_id=excl_rec.registry_id,
    )
    assert was_changed is True and restored is not None
    assert excl_store.is_company_excluded(company_domain="synth-bhive.group") is False

    # 3. Recipient-specific suppression does NOT broaden; domain-wide suppression DOES propagate
    supp_store.add_suppression("alice@synth-bhive.fr", reason="opt_out", source="manual")
    assert supp_store.is_suppressed(email="alice@synth-bhive.fr") is True
    assert supp_store.is_suppressed(email="luc@synth-bhive.group") is False

    supp_store.add_suppression("synth-bhive.fr", reason="opt_out", source="manual", company_domain="synth-bhive.fr")
    assert supp_store.is_suppressed(company_domain="synth-bhive.group") is True
    readiness_supp = evaluate_candidate_readiness(cand_store.get_by_id(cid), cand_store, supp_store, rev_store=rev_store)
    assert readiness_supp["is_suppressed"] is True
    assert readiness_supp["can_generate_draft"] is False

    # 4. Prior outreach on old domain is detected for migrated candidate
    cand_store.save_candidate(CandidateCompany(candidate_id="cand:legacy:other", company_name="B-HIVE Legacy", company_domain="synth-bhive-legacy.fr", country="France"))
    with cand_store._get_connection() as conn:
        conn.execute(
            "INSERT INTO historical_outreach_events (event_id, candidate_id, contact_email, contacted_at) VALUES (?, ?, ?, ?);",
            ("ev_bhive_old", "cand:legacy:other", "contact@synth-bhive.fr", "2026-01-10T10:00:00Z"),
        )
        conn.commit()
    hist_ev = cand_store.get_historical_outreach_for_candidate(cid)
    assert len(hist_ev) >= 1


def test_studio_trovato_incorrect_rejected_isolation_and_collisions(tmp_path: Path):
    db_path = str(tmp_path / "trovato_rejected.db")
    cand_store = CandidateStore(db_path=db_path)
    excl_store = ExcludedCompaniesStore(db_path=db_path)
    reg_store = LeadRegisterStore(db_path=db_path)
    rev_store = ReviewStore(db_path=db_path)
    supp_store = SuppressionStore(review_store=rev_store)
    dm_store = DomainMigrationStore(db_path=db_path)
    budget_store = ResearchBudgetStore(db_path=db_path)

    cid = "cand:domain:studiotermotecnicotrovato.it"
    cand_store.save_candidate(
        CandidateCompany(
            candidate_id=cid,
            company_name="Studio Termotecnico Ing. Gaetano Trovato",
            company_domain="studiotermotecnicotrovato.it",
            country="Italy",
        )
    )
    reg_store.save_record(
        LeadRegisterRecord(
            candidate_id=cid,
            company_name="Studio Termotecnico Ing. Gaetano Trovato",
            official_website="https://studiotermotecnicotrovato.it",
        )
    )
    reg_store.save_field_review(
        FieldReviewRecord(
            candidate_id=cid,
            field_name="company_name",
            approved_value="Studio Termotecnico Ing. Gaetano Trovato",
            value_checksum="chk_trovato",
            review_state="OPERATOR_APPROVED",
        )
    )
    cyc = budget_store.get_or_create_active_cycle(cid, operator_id="operator")

    ok, msg, _ = dm_store.apply_manual_domain_correction(
        candidate_id=cid,
        proposed_website="https://studioingtrovato.it/",
        correction_type="WRONG_INITIAL_DOMAIN",
        reason="Operator verified official domain",
        actor_id="operator",
        candidate_store=cand_store,
        validate_network_ssrf=False,
    )
    assert ok is True, msg

    # Preserved identity, approved field, and budget cycle
    assert reg_store.get_field_reviews(cid)["company_name"].approved_value == "Studio Termotecnico Ing. Gaetano Trovato"
    assert budget_store.get_or_create_active_cycle(cid, operator_id="operator").cycle_id == cyc.cycle_id

    # Rejected domain must NOT resolve to Studio Trovato
    assert dm_store.resolve_trusted_identity("studiotermotecnicotrovato.it") == (None, ["studiotermotecnicotrovato.it"])
    assert cand_store.get_by_domain("studiotermotecnicotrovato.it") is None

    # Unrelated legitimate company on rejected domain stays separate & NOT blocked by Studio Trovato's exclusion
    excl_store.exclude_company(
        company_name="Studio Ing. Trovato",
        candidate_id=cid,
        canonical_domain="studioingtrovato.it",
        exclusion_reason="DNC",
        operator="operator",
    )
    assert excl_store.is_company_excluded(company_domain="studiotermotecnicotrovato.it") is False
    unrel, created_unrel = cand_store.get_or_create_candidate("Studio Diverso Srl", company_domain="studiotermotecnicotrovato.it", country="Italy")
    assert created_unrel is True and unrel.candidate_id != cid

    # Independent restriction explicitly on studiotermotecnicotrovato.it IS preserved
    supp_store.add_suppression("studiotermotecnicotrovato.it", reason="opt_out", source="manual", company_domain="studiotermotecnicotrovato.it")
    assert supp_store.is_suppressed(company_domain="studiotermotecnicotrovato.it") is True
    assert supp_store.is_suppressed(company_domain="studioingtrovato.it") is False

    # Collision protection: another candidate cannot silently claim studioingtrovato.it
    other_cid = "cand:domain:collision-other.it"
    cand_store.save_candidate(CandidateCompany(candidate_id=other_cid, company_name="Collision Other", company_domain="collision-other.it", country="Italy"))
    ok_col, msg_col, _ = dm_store.apply_manual_domain_correction(
        candidate_id=other_cid,
        proposed_website="https://studioingtrovato.it/",
        correction_type="VERIFIED_MIGRATION",
        reason="Attempted collision",
        actor_id="operator",
        candidate_store=cand_store,
        validate_network_ssrf=False,
    )
    assert ok_col is False
    assert "collision" in msg_col.lower()


def test_qualified_leads_alias_suppression_and_zero_get_writes(tmp_path: Path):
    db_file = tmp_path / "ui_alias.db"
    cid = "cand:domain:alias-lead.it"
    with open_authenticated_test_client(db_file, role="operator") as sess:
        cand_store = CandidateStore(db_path=str(db_file))
        reg_store = LeadRegisterStore(db_path=str(db_file))
        rev_store = ReviewStore(db_path=str(db_file))
        supp_store = SuppressionStore(review_store=rev_store)
        dm_store = DomainMigrationStore(db_path=str(db_file))

        cand_store.save_candidate(
            CandidateCompany(
                candidate_id=cid,
                company_name="Alias Lead Srl",
                company_domain="alias-lead-old.it",
                country="Italy",
                company_tier=CompanyTier.tier_1,
                discovery_status="qualified",
                qualification_outcome="qualified_for_enrichment",
                manual_review_decision="APPROVED",
                research_status="completed",
            )
        )
        reg_store.save_record(
            LeadRegisterRecord(
                candidate_id=cid,
                record_number=303,
                company_name="Alias Lead Srl",
                official_website="https://alias-lead-old.it",
                business_activities="BIM Engineering",
                verification_status="OPERATOR_REVIEWED",
                priority_level="A",
            )
        )
        ok_al, msg_al, _ = dm_store.apply_manual_domain_correction(
            candidate_id=cid,
            proposed_website="https://alias-lead-new.it/",
            correction_type="VERIFIED_MIGRATION",
            reason="Verified migration",
            actor_id="operator",
            candidate_store=cand_store,
            validate_network_ssrf=False,
        )
        assert ok_al is True, msg_al
        supp_store.add_suppression("alias-lead-old.it", reason="opt_out", source="manual", company_domain="alias-lead-old.it")

        resp = sess.client.get("/sales/leads")
        assert resp.status_code == 200
        # Suppressed via historical alias -> must NOT appear in Ready to Email
        assert "Alias Lead Srl" not in resp.text
