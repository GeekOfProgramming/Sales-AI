"""
Focused tests for Research Import Final Safety Adjustment.

Covers:
1. Company identity matching:
   - Does not merge based solely on exact normalized name when multiple candidates exist or verified domains conflict.
   - Returns ambiguous identity result for operator review instead.
   - Never overwrites an existing verified domain based on an uncertain match.
   - Preview and Confirm matching decisions are consistent.

2. Outreach eligibility:
   - All newly imported research-only Candidates start with cold_outreach_allowed=False.
   - Preserves genuine DNC and exclusion restrictions.
   - Research import never automatically authorizes sending.
"""

import sqlite3
import pytest
from pathlib import Path

from sales_engine.candidates.candidate_store import CandidateStore, CandidateCompany
from sales_engine.candidates.exclusion_store import ExcludedCompaniesStore
from sales_engine.candidates.models import DiscoveryStatus, QualificationOutcome
from sales_engine.historical.importer import HistoricalImporter, HistoricalRecord
from sales_engine.leads.register_models import LeadRegisterRecord
from sales_engine.leads.register_store import LeadRegisterStore

RESEARCH_WORKBOOK_PATH = Path("data/staging/pyBIM_Lead_Research_13_Columns_Short_2026-11-04.xlsx")


@pytest.fixture
def disposable_env(tmp_path, monkeypatch):
    db_file = tmp_path / "safety_adjust_test.db"
    store = CandidateStore(str(db_file))
    reg_store = LeadRegisterStore(str(db_file))
    reg_store._init_db()
    importer = HistoricalImporter(store=store)

    monkeypatch.setenv("SALES_OUTREACH_DB", str(db_file))
    monkeypatch.setenv("EMAIL_SEND_ENABLED", "false")

    yield {
        "store": store,
        "reg_store": reg_store,
        "importer": importer,
        "db_file": db_file,
    }


def test_01_company_identity_matching_ambiguity_and_domain_conflict(disposable_env):
    """
    Test 1: Company identity matching safety.
    - Multiple existing candidates with same normalized name -> ambiguous, quarantined for operator review.
    - Domain conflict (row domain != candidate verified domain) -> ambiguous, quarantined for operator review.
    - Does not overwrite existing verified domain on uncertain match.
    - Preview and confirm matching decisions are consistent.
    """
    store = disposable_env["store"]
    importer = disposable_env["importer"]

    # Seed 2 candidates with the same normalized name but different candidate_ids
    cand1 = CandidateCompany(
        candidate_id="cand:dup1",
        company_name="Alpha Engineering",
        normalized_company_name="alpha engineering",
        company_domain="alpha-north.it",
        country="Italy",
        discovery_status=DiscoveryStatus.researching,
        cold_outreach_allowed=False,
    )
    cand2 = CandidateCompany(
        candidate_id="cand:dup2",
        company_name="Alpha Engineering",
        normalized_company_name="alpha engineering",
        company_domain="alpha-south.it",
        country="Italy",
        discovery_status=DiscoveryStatus.researching,
        cold_outreach_allowed=False,
    )
    store.save_candidate(cand1)
    store.save_candidate(cand2)

    # Seed 1 candidate with a verified domain to test domain conflict
    cand_conflict = CandidateCompany(
        candidate_id="cand:beta",
        company_name="Beta Architects",
        normalized_company_name="beta architects",
        company_domain="beta-verified.it",
        country="Italy",
        discovery_status=DiscoveryStatus.researching,
        cold_outreach_allowed=False,
    )
    store.save_candidate(cand_conflict)

    # Record A: matches normalized name "Alpha Engineering" without domain, but 2 candidates exist
    rec_mult = HistoricalRecord(
        source_file="test.xlsx",
        sheet_name="Research",
        row_number=1,
        company_name="Alpha Engineering",
        domain=None,
        tier_hint="B",
        notes="Multiple candidates match",
        source_url=None,
        contact_name=None,
        contact_role=None,
        country="Italy",
    )

    # Record B: matches name "Beta Architects", but brings a conflicting domain "beta-new.it"
    rec_conf = HistoricalRecord(
        source_file="test.xlsx",
        sheet_name="Research",
        row_number=2,
        company_name="Beta Architects",
        domain="beta-new.it",
        tier_hint="A",
        notes="Conflicting domain provided",
        source_url=None,
        contact_name=None,
        contact_role=None,
        country="Italy",
    )

    # 1. Preview checks
    preview_res = importer.preview_lead_research_import([rec_mult, rec_conf])
    assert preview_res["ambiguous_unresolved_count"] == 2
    assert preview_res["existing_candidate_matches"] == 0
    assert preview_res["new_candidate_proposals"] == 0

    reasons = [p["reason"] for p in preview_res["proposals_detail"] if p.get("status") == "AMBIGUOUS_UNRESOLVED"]
    assert any("Multiple existing candidates" in r for r in reasons)
    assert any("Domain conflict" in r for r in reasons)

    # 2. Confirm checks (import_lead_research_records)
    import_res = importer.import_lead_research_records([rec_mult, rec_conf])
    assert import_res.companies_created == 0
    assert import_res.companies_updated == 0
    assert import_res.duplicates_skipped == 2

    # Verify existing verified domain was NOT overwritten or corrupted
    beta_after = store.get_by_id("cand:beta")
    assert beta_after.company_domain == "beta-verified.it"


def test_02_outreach_eligibility_cold_outreach_false_and_exclusions(disposable_env):
    """
    Test 2: Outreach eligibility safety.
    - All newly imported research-only Candidates start with cold_outreach_allowed=False.
    - Active exclusions/DNC are strictly preserved and skipped.
    - Research import never automatically authorizes sending.
    """
    store = disposable_env["store"]
    importer = disposable_env["importer"]
    db_file = disposable_env["db_file"]

    # Register an exclusion for an excluded company
    excl_store = ExcludedCompaniesStore(str(db_file))
    excl_store._init_db()
    excl_store.exclude_company(
        canonical_domain="excluded-firm.it",
        company_name="Excluded Firm Srl",
        exclusion_reason="MANUAL_EXCLUSION",
        operator_note="DNC Operator Restriction",
    )

    rec_normal = HistoricalRecord(
        source_file="test.xlsx",
        sheet_name="Research",
        row_number=1,
        company_name="Novel BIM Studio",
        domain="novel-bim.it",
        tier_hint="B",
        notes="Solid BIM portfolio",
        source_url="https://novel-bim.it",
        contact_name="Marco Rossi",
        contact_role="BIM Director",
        country="Italy",
        priority_reason="Solid BIM portfolio",
    )
    rec_unverified = HistoricalRecord(
        source_file="test.xlsx",
        sheet_name="Research",
        row_number=2,
        company_name="Novel NoDomain Studio",
        domain=None,
        tier_hint="C",
        notes="Unverified web",
        source_url=None,
        contact_name=None,
        contact_role=None,
        country="Italy",
        priority_reason="Unverified web",
    )
    rec_excluded = HistoricalRecord(
        source_file="test.xlsx",
        sheet_name="Research",
        row_number=3,
        company_name="Excluded Firm Srl",
        domain="excluded-firm.it",
        tier_hint="C",
        notes="Excluded",
        source_url=None,
        contact_name=None,
        contact_role=None,
        country="Italy",
    )

    # 1. Preview should exclude rec_excluded
    prev = importer.preview_lead_research_import([rec_normal, rec_unverified, rec_excluded])
    assert prev["excluded_dnc_count"] == 1
    assert prev["new_candidate_proposals"] == 2

    # 2. Import records
    res = importer.import_lead_research_records([rec_normal, rec_unverified, rec_excluded])
    assert res.companies_created == 2
    assert res.duplicates_skipped == 1  # excluded firm skipped

    # Verify cold_outreach_allowed is False on both newly created candidates
    cand_norm = store.get_by_domain("novel-bim.it")
    assert cand_norm is not None
    assert cand_norm.cold_outreach_allowed is False, "Research-only candidate must start with cold_outreach_allowed=False"

    cid_nodom = store.generate_company_id("Novel NoDomain Studio", None, "Italy")
    cand_nodom = store.get_by_id(cid_nodom)
    assert cand_nodom is not None
    assert cand_nodom.cold_outreach_allowed is False, "Research-only candidate without domain must start with cold_outreach_allowed=False"


def _row_counts(db_file: Path) -> dict:
    with sqlite3.connect(str(db_file)) as conn:
        return {
            tbl: conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            for tbl in (
                "candidate_companies",
                "candidate_contacts",
                "historical_imports",
                "historical_contacts",
                "lead_register_records",
                "discovery_observations",
            )
        }


def test_03_excluded_companies_blocked_with_zero_partial_artifacts(disposable_env):
    """
    Fix A: Enforces ExcludedCompaniesStore for domain exclusions, name-only exclusions,
    excluded new firms, and excluded existing candidates with zero partial writes.
    """
    store = disposable_env["store"]
    importer = disposable_env["importer"]
    db_file = disposable_env["db_file"]
    excl_store = ExcludedCompaniesStore(str(db_file))
    excl_store._init_db()

    # 1. Domain exclusion for a new company (canonicalized from full URL on input)
    excl_store.exclude_company(
        canonical_domain="blocked-domain.it",
        company_name="Different Stored Label",
        exclusion_reason="MANUAL_EXCLUSION",
    )
    # 2. Name-only exclusion (no domain)
    excl_store.exclude_company(
        canonical_domain=None,
        company_name="Name Only Blocked Srl",
        exclusion_reason="NOT_TARGET",
    )
    # 3. Pre-existing candidate excluded by candidate_id
    existing_excl = CandidateCompany(
        candidate_id="cand:domain:existing-excluded.it",
        company_name="Existing Excluded Firm",
        normalized_company_name="existing excluded firm",
        company_domain="existing-excluded.it",
        city="Milan",
        cold_outreach_allowed=False,
    )
    store.save_candidate(existing_excl)
    excl_store.exclude_company(
        candidate_id="cand:domain:existing-excluded.it",
        canonical_domain="existing-excluded.it",
        company_name="Existing Excluded Firm",
        exclusion_reason="WRONG_COMPANY",
    )

    counts_before = _row_counts(db_file)

    rec_dom = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=10,
        company_name="Incoming URL Variant Name",
        domain="https://www.blocked-domain.it/about",
        emails=["contact@blocked-domain.it"],
        country="Italy",
    )
    rec_name = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=11,
        company_name="Name Only Blocked Srl",
        domain=None,
        emails=["info@nameonlyblocked.it"],
        country="Italy",
    )
    rec_existing = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=12,
        company_name="Existing Excluded Alias",
        domain="existing-excluded.it",
        emails=["sales@existing-excluded.it"],
        city="Rome",
        country="Italy",
    )

    prev = importer.preview_lead_research_import([rec_dom, rec_name, rec_existing])
    assert prev["excluded_dnc_count"] == 3
    assert prev["new_candidate_proposals"] == 0
    assert prev["existing_candidate_matches"] == 0

    res = importer.import_lead_research_records([rec_dom, rec_name, rec_existing])
    assert res.companies_created == 0
    assert res.companies_updated == 0
    assert res.duplicates_skipped == 3
    assert res.contacts_extracted == 0

    # Zero partial artifacts written across all tables, existing candidate untouched
    assert _row_counts(db_file) == counts_before
    existing_after = store.get_by_id("cand:domain:existing-excluded.it")
    assert existing_after.city == "Milan"
    assert existing_after.aliases == []


def test_04_exclusion_introduced_after_preview_and_fail_closed_error(disposable_env, monkeypatch):
    """
    Fix A: Confirmation re-evaluates live exclusion state after preview, and
    fails closed if exclusion evaluation errors before mutating the failing record.
    """
    importer = disposable_env["importer"]
    db_file = disposable_env["db_file"]
    excl_store = ExcludedCompaniesStore(str(db_file))
    excl_store._init_db()

    rec_late_excl = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=20,
        company_name="Late Exclusion Studio",
        domain="late-excl.it",
        emails=["team@late-excl.it"],
        country="Italy",
    )

    prev = importer.preview_lead_research_import([rec_late_excl])
    assert prev["new_candidate_proposals"] == 1
    assert prev["excluded_dnc_count"] == 0
    assert _row_counts(db_file)["candidate_companies"] == 0

    # Operator excludes company AFTER preview
    excl_store.exclude_company(
        canonical_domain="late-excl.it",
        company_name="Late Exclusion Studio",
        exclusion_reason="MANUAL_EXCLUSION",
    )

    res = importer.import_lead_research_records([rec_late_excl])
    assert res.companies_created == 0
    assert res.duplicates_skipped == 1
    assert _row_counts(db_file) == {
        "candidate_companies": 0,
        "candidate_contacts": 0,
        "historical_imports": 0,
        "historical_contacts": 0,
        "lead_register_records": 0,
        "discovery_observations": 0,
    }

    # Exclusion check failure must fail closed rather than treating record as allowed
    class BrokenExclStore:
        def is_company_excluded(self, **kwargs):
            raise RuntimeError("Exclusion registry unavailable")

    rec_fail_closed = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=21,
        company_name="Fail Closed Studio",
        domain="failclosed.it",
        emails=["info@failclosed.it"],
        country="Italy",
    )
    with pytest.raises(RuntimeError, match="Exclusion registry unavailable"):
        importer.import_lead_research_records([rec_fail_closed], excl_store=BrokenExclStore())

    assert _row_counts(db_file)["candidate_companies"] == 0
    assert _row_counts(db_file)["historical_imports"] == 0


def test_05_strict_identity_resolution_matches_new_and_quarantined_zero_partial_writes(disposable_env):
    """
    Fix B: Verifies exact canonical-domain match, unique compatible name match,
    genuinely new company creation, idempotent repeat import preserving OPERATOR_REVIEWED,
    and zero partial writes on rejected ambiguous/conflicting records.
    """
    store = disposable_env["store"]
    reg_store = disposable_env["reg_store"]
    importer = disposable_env["importer"]
    db_file = disposable_env["db_file"]

    # 1. Existing candidate matched by canonical domain from messy URL
    c_dom = CandidateCompany(
        candidate_id="cand:domain:exactmatch.it",
        company_name="Exact Match Srl",
        normalized_company_name="exact match",
        company_domain="exactmatch.it",
        country="Italy",
        cold_outreach_allowed=True,
    )
    store.save_candidate(c_dom)

    # 2. Unique existing candidate without domain matched by normalized name and enriched cleanly
    c_nodom = CandidateCompany(
        candidate_id="cand:name:uniquename:italy",
        company_name="Unique Name S.r.l.",
        normalized_company_name="unique name",
        company_domain=None,
        country="Italy",
        cold_outreach_allowed=False,
    )
    store.save_candidate(c_nodom)

    # Mark c_dom as OPERATOR_REVIEWED to ensure repeated research import preserves it
    reg_store.save_record(LeadRegisterRecord(
        candidate_id="cand:domain:exactmatch.it",
        company_name="Exact Match Srl",
        priority_level="A",
        priority_rationale="Operator reviewed rationale",
        verification_status="OPERATOR_REVIEWED",
    ))

    rec_dom_match = HistoricalRecord(
        source_file="res.xlsx",
        sheet_name="Research",
        row_number=1,
        company_name="Exact Match Alias",
        domain="https://www.exactmatch.it/team",
        country="Italy",
        city="Torino",
    )
    rec_unique_match = HistoricalRecord(
        source_file="res.xlsx",
        sheet_name="Research",
        row_number=2,
        company_name="Unique Name",
        domain="uniquename.it",
        country="Italy",
    )
    rec_new = HistoricalRecord(
        source_file="res.xlsx",
        sheet_name="Research",
        row_number=3,
        company_name="Brand New Engineering S.r.l.",
        domain="brandnew-eng.it",
        emails=["hello@brandnew-eng.it"],
        country="Italy",
    )

    res1 = importer.import_lead_research_records([rec_dom_match, rec_unique_match, rec_new])
    assert res1.companies_created == 1
    assert res1.companies_updated == 2
    assert res1.duplicates_skipped == 0

    assert store.get_by_id("cand:domain:exactmatch.it").city == "Torino"
    assert store.get_by_id("cand:name:uniquename:italy").company_domain == "uniquename.it"
    new_cand = store.get_by_domain("brandnew-eng.it")
    assert new_cand is not None
    assert new_cand.normalized_company_name == "brand new engineering"
    assert new_cand.cold_outreach_allowed is False

    # Repeat import of accepted records: idempotent, 0 new companies, OPERATOR_REVIEWED preserved
    res2 = importer.import_lead_research_records([rec_dom_match, rec_unique_match, rec_new])
    assert res2.companies_created == 0
    assert res2.companies_updated == 3
    assert len(store.list_candidates()) == 3
    rev_rec = reg_store.get_record("cand:domain:exactmatch.it")
    assert rev_rec.verification_status == "OPERATOR_REVIEWED"
    assert rev_rec.priority_rationale == "Operator reviewed rationale"

    # Rejected conflicting/ambiguous rows write ZERO partial contacts or imports
    store.save_candidate(CandidateCompany(
        candidate_id="cand:dup-b",
        company_name="Brand New Engineering",
        normalized_company_name="brand new engineering",
        company_domain="brandnew-other.it",
        country="Italy",
        cold_outreach_allowed=False,
    ))
    counts_pre_reject = _row_counts(db_file)
    rec_ambig = HistoricalRecord(
        source_file="res.xlsx",
        sheet_name="Research",
        row_number=4,
        company_name="Brand New Engineering",
        domain=None,
        emails=["shouldnotcreate@brandnew.it"],
        country="Italy",
    )
    rec_conflict = HistoricalRecord(
        source_file="res.xlsx",
        sheet_name="Research",
        row_number=5,
        company_name="Exact Match",
        domain="exactmatch-conflict.it",
        emails=["shouldnotcreate@exactmatch-conflict.it"],
        country="Italy",
    )
    prev_rej = importer.preview_lead_research_import([rec_ambig, rec_conflict])
    assert prev_rej["ambiguous_unresolved_count"] == 2
    assert prev_rej["new_candidate_proposals"] == 0

    res_rej = importer.import_lead_research_records([rec_ambig, rec_conflict])
    assert res_rej.companies_created == 0
    assert res_rej.companies_updated == 0
    assert res_rej.duplicates_skipped == 2
    assert _row_counts(db_file) == counts_pre_reject


def test_06_outreach_eligibility_independent_stored_state_and_policy_separation(disposable_env):
    """
    Fix C: Independently verifies SQLite stored cold_outreach_allowed values without
    conflating exclusion checks, covers uncontacted status preservation, ineligible update
    preservation, legitimate existing authorization preservation, and IMPORT-NEW-02 separation.
    """
    store = disposable_env["store"]
    importer = disposable_env["importer"]
    db_file = disposable_env["db_file"]

    # Existing ineligible candidate must NOT be promoted to eligible
    store.save_candidate(CandidateCompany(
        candidate_id="cand:domain:ineligible.it",
        company_name="Ineligible Firm",
        normalized_company_name="ineligible firm",
        company_domain="ineligible.it",
        country="Italy",
        cold_outreach_allowed=False,
    ))
    # Existing legitimately authorized candidate without past contact keeps authorization
    store.save_candidate(CandidateCompany(
        candidate_id="cand:domain:authorized.it",
        company_name="Authorized Firm",
        normalized_company_name="authorized firm",
        company_domain="authorized.it",
        country="Italy",
        cold_outreach_allowed=True,
    ))

    rec_new_none = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=1,
        company_name="Research None Status Srl",
        domain="res-none.it",
        raw_outreach_status=None,
        country="Italy",
    )
    rec_new_uncontacted = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=2,
        company_name="Research Uncontacted Srl",
        domain=None,
        raw_outreach_status="بررسی اولیه",
        country="Italy",
    )
    rec_upd_inelig = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=3,
        company_name="Ineligible Firm",
        domain="ineligible.it",
        raw_outreach_status="بررسی اولیه",
        country="Italy",
    )
    rec_upd_auth = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=4,
        company_name="Authorized Firm",
        domain="authorized.it",
        raw_outreach_status="بررسی اولیه",
        country="Italy",
    )

    res1 = importer.import_lead_research_records([
        rec_new_none, rec_new_uncontacted, rec_upd_inelig, rec_upd_auth
    ])
    assert res1.companies_created == 2
    assert res1.companies_updated == 2

    # Repeat research import keeps newly created research candidates cold_outreach_allowed=0
    importer.import_lead_research_records([rec_new_none, rec_new_uncontacted])

    with sqlite3.connect(str(db_file)) as conn:
        rows = {
            r[0]: r[1]
            for r in conn.execute("SELECT candidate_id, cold_outreach_allowed FROM candidate_companies").fetchall()
        }

    assert rows["cand:domain:res-none.it"] == 0
    cid_uncontacted = store.generate_company_id("Research Uncontacted Srl", None, "Italy")
    assert rows[cid_uncontacted] == 0
    assert rows["cand:domain:ineligible.it"] == 0
    assert rows["cand:domain:authorized.it"] == 1

    # Generic historical import_records retains IMPORT-NEW-02 uncontacted outreach default
    rec_hist = HistoricalRecord(
        source_file="history.xlsx",
        sheet_name="Italy",
        row_number=1,
        company_name="Historical Uncontacted Studio",
        domain="hist-uncontacted.it",
        raw_outreach_status="بررسی اولیه",
        country="Italy",
    )
    res_hist = importer.import_records([rec_hist])
    assert res_hist.companies_created == 1
    with sqlite3.connect(str(db_file)) as conn:
        hist_allowed = conn.execute(
            "SELECT cold_outreach_allowed FROM candidate_companies WHERE company_domain = 'hist-uncontacted.it'"
        ).fetchone()[0]
    assert hist_allowed == 1


def test_07_preview_non_mutating_and_revalidates_changed_identity_on_confirm(disposable_env):
    """
    Preview must not mutate database state, and confirm must revalidate identity
    state if competing candidates appear between preview and confirm.
    """
    store = disposable_env["store"]
    importer = disposable_env["importer"]
    db_file = disposable_env["db_file"]

    rec_changing = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=30,
        company_name="Contested Studio",
        domain=None,
        country="Italy",
    )

    prev = importer.preview_lead_research_import([rec_changing])
    assert prev["new_candidate_proposals"] == 1
    assert _row_counts(db_file) == {
        "candidate_companies": 0,
        "candidate_contacts": 0,
        "historical_imports": 0,
        "historical_contacts": 0,
        "lead_register_records": 0,
        "discovery_observations": 0,
    }

    # Introduce two conflicting candidates with the same normalized name AFTER preview
    store.save_candidate(CandidateCompany(
        candidate_id="cand:contested-1",
        company_name="Contested Studio",
        normalized_company_name="contested studio",
        company_domain="contested-a.it",
        country="Italy",
    ))
    store.save_candidate(CandidateCompany(
        candidate_id="cand:contested-2",
        company_name="Contested Studio",
        normalized_company_name="contested studio",
        company_domain="contested-b.it",
        country="Italy",
    ))

    res = importer.import_lead_research_records([rec_changing])
    assert res.companies_created == 0
    assert res.companies_updated == 0
    assert res.duplicates_skipped == 1
    assert len(store.list_candidates()) == 2


def test_08_injected_exclusion_store_identity_mismatch_and_strict_bypass_guards(disposable_env, tmp_path):
    """
    Verifies:
    - Injecting an ExcludedCompaniesStore pinned to a different DB fails closed (ValueError)
      with zero mutations to either database.
    - Forwarding operator_decisions under strict Research Import fails closed (ValueError).
    - Strict Research idempotency still surfaces non-PK constraint errors (not swallowed).
    """
    importer = disposable_env["importer"]
    db_file = disposable_env["db_file"]
    other_db = tmp_path / "other_unrelated.db"
    wrong_excl_store = ExcludedCompaniesStore(str(other_db))

    rec = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=1,
        company_name="Identity Guard Firm",
        domain="identity-guard.it",
        country="Italy",
    )

    with pytest.raises(ValueError, match="does not match importer store database identity"):
        importer.preview_lead_research_import([rec], excl_store=wrong_excl_store)

    with pytest.raises(ValueError, match="does not match importer store database identity"):
        importer.import_lead_research_records([rec], excl_store=wrong_excl_store)

    with pytest.raises(ValueError, match="Operator decision overrides are not supported"):
        importer.import_records(
            [rec],
            operator_decisions=[{"sheet_name": "Research", "row_number": 1, "decision_type": "ACCEPT_DEFAULT"}],
            _strict_research_policy=True,
        )

    assert _row_counts(db_file)["candidate_companies"] == 0
    assert _row_counts(db_file)["historical_imports"] == 0

    # Strict idempotency uses targeted ON CONFLICT(import_hash) DO NOTHING, so unrelated NOT NULL errors still raise
    bad_rec = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=2,
        company_name="Schema Fail Firm",
        domain="schema-fail.it",
        country="Italy",
    )
    bad_rec.source_file = None  # violates historical_imports.source_file NOT NULL
    with pytest.raises(sqlite3.IntegrityError):
        importer.import_lead_research_records([bad_rec])


def test_09_in_memory_store_exclusion_bypass_rejected_fail_closed():
    """
    Matching ':memory:' db_path strings must NOT be treated as a shared SQLite database:
    both default and separately constructed ExcludedCompaniesStore(':memory:') instances
    fail closed before any preview or strict Research Import mutation occurs.
    """
    mem_store = CandidateStore(":memory:")
    mem_importer = HistoricalImporter(store=mem_store)
    separate_excl = ExcludedCompaniesStore(":memory:")
    separate_excl.exclude_company(
        canonical_domain="mem-excluded.it",
        company_name="Memory Excluded Firm",
        exclusion_reason="MANUAL_EXCLUSION",
    )

    rec = HistoricalRecord(
        source_file="research.xlsx",
        sheet_name="Research",
        row_number=1,
        company_name="Memory Excluded Firm",
        domain="mem-excluded.it",
        country="Italy",
    )

    # Unshared default and injected ':memory:' stores must fail closed in both preview and confirm
    with pytest.raises(ValueError, match="':memory:'"):
        mem_importer.preview_lead_research_import([rec])

    with pytest.raises(ValueError, match="':memory:'"):
        mem_importer.import_lead_research_records([rec])

    with pytest.raises(ValueError, match="':memory:'"):
        mem_importer.preview_lead_research_import([rec], excl_store=separate_excl)

    with pytest.raises(ValueError, match="':memory:'"):
        mem_importer.import_lead_research_records([rec], excl_store=separate_excl)

    assert len(mem_store.list_candidates()) == 0
