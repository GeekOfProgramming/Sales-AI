# Phase 2 Knowledge-Based Qualification & AI Handoff (STAB-04B)

**Date:** 2026-12-15

## 1. Field Source Precedence

- **Company Name / Domain:** `candidate_companies` (canonical domain governance); `lead_register_records.official_website` for display website.
- **Location:** `candidate_companies.city` / `country` -> fallback to `lead_register_records.geographic_location` (display-only, never overwrites `candidate_companies` on GET).
- **Qualification & BIM Maturity:** `company_qualification_assessments` (`qual_assessment.assessment`, loaded *before* AI Brief construction) -> normalized via `normalize_enum_label()` (never `BIMMaturity.unknown`).
- **Service Metadata:** Enriched from `PybimKnowledgeStore` (`init_db=False`) using recorded `knowledge_provenance.snapshot_id` -> active snapshot; unknown service IDs remain `UNKNOWN / UNRESOLVED`.

## 2. Evidence URL & Claim Rules

- `canonicalize_and_dedupe_urls()` deduplicates `other_links_and_references` + `evidence_urls` conservatively while retaining distinct query params and multilingual paths.
- `is_generic_non_project_url()` excludes `privacy`, `cookie`, `legal`, `about`, `contact`, and root pages from commercial project references while preserving them in Source Evidence URLs.
- Hardcoded unsupported automation/modeling/outsourcing claims were removed from `generate_ai_brief_text()`.

## 3. Email Composer Handoff Contract (For STAB-04C)

Context passed to Email Composer must include:
- Approved company fields (`lead_register_records` + `field_reviews`), `qual_assessment` (clearly marked as analytical/proposed), enriched eligible pyBIM services (`user_confirmed_ready` vs `catalogued_phase1` vs `user_confirmed_conditional`), deduplicated evidence, commercial restrictions, and `knowledge_provenance`.
- **Language Rule:** `Italy -> Italian (it)`, `Other countries -> English (en)`, `Unknown country -> UNKNOWN (intended fallback: English; never infer country from domain suffix alone)`.

## 4. Known STAB-05 Carry-Forward Items

1. Coordinated manual backup coverage for all four active databases (`sales_outreach.db`, `research_cache.sqlite3`, `llm_usage.db`, `pybim_knowledge.sqlite3`).
2. Legacy `Knowledge-Input` test paths (`C:\Sales-AI-Dev\Knowledge-Input`).
3. Correct operational import paths.
4. Verified manual import and activation in Operations.
5. Research Commits traceability fixture (`test_research_commits_traceability_02e.py`).
6. Remaining financial admission tests.
7. Integrated browser verification.
