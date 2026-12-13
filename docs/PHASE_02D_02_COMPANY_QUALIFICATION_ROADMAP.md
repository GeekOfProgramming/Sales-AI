# PHASE-02D-02 — Intelligent Company Qualification & Strategic Fit Assessment (Roadmap) & PHASE-02K-04 Consumer Contract

- **Status:** `REGISTERED — NOT YET IMPLEMENTED`
- **Branch:** `feature/sales-ai-intelligent-discovery-research`
- **Registered In:** `PHASE-02K-03B`
- **Prerequisites:** `PHASE-02K-01/02/03/03B` (Central pyBIM Knowledge Base), `PHASE-02A-02..05A` (Strategic Discovery Profile & Relevance Scorer)

---

## 1. Mission 4: PHASE-02D-02 — Intelligent Company Qualification & Strategic Fit Assessment

### 1.1 Purpose & Scope Boundary
`PHASE-02D-02` defines the future structured company qualification layer that combines verified crawled/researched company evidence with the active approved `PybimKnowledgeSnapshot` and `DiscoveryStrategyProfile`.

**Out of scope for `02K-03B`:** No classifier, page-selection, Research prompt, or email-drafting implementation is included in `02K-03B`. This document establishes the authoritative contract for `PHASE-02D-02` implementation.

### 1.2 Required Qualification Dimensions
Every qualified company assessment must separate factual company attributes, strategic fit scoring, commercial relationship, and evidence quality:

1. **Company & Entity Identity**
   - `company_type` (e.g., architecture studio, MEP/structural engineering consultancy, general contractor, multidisciplinary EPC, hybrid engineering/software provider)
   - `industry` and `entity_type` (kept strictly separate from commercial relationship; directories/aggregators are entity types, not commercial relationships)
   - `company_tier` — **MUST reuse existing `CompanyTier` enum** in `sales_engine/candidates/models.py` (`tier_1`, `tier_2`, `tier_3`, `unknown`; aliases `tier1`/`tier2`/`tier3`), preserving existing `tier_confidence` and `tier_evidence` semantics.
2. **Scale, Capacity & Technical Profile**
   - `company_scale` (observed headcount/office/revenue band when evidenced; `unknown` when absent)
   - `engineering_capacity` (in-house disciplines, multidisciplinary coordination capability)
   - `project_scale_complexity` (typology, asset complexity, multi-discipline scope)
   - `bim_maturity` (observed ISO 19650 / openBIM / IFC / CDE / LOD signals; never inferred without evidence)
   - `revit_digital_capabilities` (Revit, Dynamo, Revit API, Python/C#, computational design, automation signals)
3. **Strategic Fit & Commercial Alignment**
   - `strategic_relevance` (0–100 observed fit score computed deterministically from `DiscoveryStrategyProfile` weights)
   - `commercial_compatibility` (alignment with pyBIM's active delivery model and capacity)
   - `relevant_pybim_services` (subset of **approved** service IDs from the active `PybimKnowledgeSnapshot` — exclusively `user_confirmed_ready` or explicitly flagged `user_confirmed_conditional`; never unapproved, withdrawn, or roadmap-only Phase II/III initiatives)
   - `collaboration_relationship` (non-exclusive commercial relationship set: `potential_customer`, `technical_partner`, `potential_competitor`, `unrelated`)
   - `research_priority` (existing `A` / `B` / `C` priority contract preserved)
4. **Evidence Quality & Anti-Hallucination Controls**
   - `evidence_confidence` (separate from observed fit score)
   - `evidence_coverage` (separate from observed fit score)
   - `missing_evidence` (explicit list of unobserved dimensions — **missing evidence is unknown, never negative**)
   - `contradictions` (explicit record of conflicting claims across pages or sources)

### 1.3 Preserved Owner-Approved Strategic Weights & Fit Bands
`PHASE-02D-02` MUST read weights from the active `DiscoveryStrategyProfile` (never hardcoded) and preserve the owner-approved V1 baseline:

| Dimension | Weight |
|---|---:|
| `bim_revit_digital_signals` | 40 |
| `service_industry_relevance` | 30 |
| `commercial_opportunity` | 20 |
| `project_technical_capacity` | 5 |
| `business_contact_info` | 5 |
| `geographic_relevance` | 0 |
| **Total** | **100** |

**Preserved Fit Bands** (`strategic_scorer.py`):
- **80–100:** `Excellent`
- **65–79:** `High`
- **40–64:** `Medium`
- **0–39:** `Low`

### 1.4 Safety & Governance Invariants
- Never automatically reject or exclude a company solely due to insufficient evidence.
- Never represent BIM recruitment or technical capability as proven outsourcing demand.
- Never fabricate company size, BIM maturity, or project scope when evidence is missing.
- Hybrid software/engineering firms must not be auto-rejected on reseller signals alone.
- All commercial approvals and final qualification overrides remain human-operator governed.

---

## 2. Mission 5: PHASE-02K-04 — Knowledge Consumer Integration Contract

All future Knowledge Base consumers (Discovery query enrichment, Research 13-field extraction, `PHASE-02D-02` Company Qualification, and Email Composer / Drafting) MUST adhere to the following runtime contract:

1. **One Frozen Knowledge Context Per Batch**
   - At batch start (never per company), the orchestrator calls `KnowledgeSyncService.check_batch_freshness()` to obtain a single immutable `FrozenKnowledgeContextRef` (`snapshot_id`, `approval_revision`, `snapshot_checksum`, `resolved_commit_sha`, `freshness_status`).
   - All companies processed within that batch bind to the same `FrozenKnowledgeContextRef` for reproducibility and auditability.
2. **Zero Per-Company External Knowledge Fetches**
   - Discovery, Research, Qualification, and Email Drafting MUST NEVER make per-company GitHub API or live `pybim.com`/`pybim.it` HTTP calls.
3. **No Full 62-Service Catalog Prompt Dumps**
   - Consumers MUST NEVER serialize the entire 62-service `PybimKnowledgeSnapshot` into a Gemini request prompt.
   - Consumers MUST query compact, task-scoped projections via `sales_engine/knowledge/accessors.py` (e.g., approved service family summaries, shortlists filtered by discipline/audience, active language policy overlay, explicit scope boundaries, and roadmap restrictions).
4. **Strict Separation of Editorial, Live Publication, and Commercial Approval**
   - Editorial updates from GitHub or live website observations NEVER auto-promote `commercial_status` or alter active outreach eligibility without explicit human approval revision.
5. **Last-Known-Good Fallback**
   - If GitHub or live website verification is unavailable or partial at batch start, consumers continue deterministically with the currently active approved `PybimKnowledgeSnapshot` and record `freshness_status` in batch provenance.

---

## 3. Verified Service Coverage Mapping (PHASE-02K-03B Evidence)

Read-only verification against `GeekOfProgramming/pyBIM` (`development/pybim-content-v1`) and live `pybim.com`/`pybim.it` `/services` pages confirmed:

- **Master Commercial Baseline (`pyBIM_Master_Service_Catalog_v2.5.json`):** `62` service lines across `6` service families (`S1: 9, S2: 13, S3: 12, S4: 8, S5: 12, S6: 8`) and `3` cross-cutting packages (`34 user_confirmed_ready`, `18 catalogued_phase1`, `10 user_confirmed_conditional`).
- **Website Editorial Structure (`lib/data/servicesPageData.js` & live `/services`):** Each language (`en`, `it`, `de`) publishes `3` high-level `coreCapabilities` cards (`Model Quality & Information Verification`, `Revit Automation & Parameter Management`, `Multidisciplinary BIM Coordination`), `3` `roadmap` phases (`Phase I: BIM Engineering Services`, `Phase II: pyBIM Cloud Connect`, `Phase III: Sovereign Enterprise Edge AI`), `4` `executionPipeline` steps, and `3` `engineeringOutcomes` columns, yielding `33` observed page headings per language.
- **Reconciliation Invariant:** The `33` live website headings are marketing/editorial page sections, **not** a 1-to-1 enumeration of the `62` catalog service lines. Reconciliation preserves all `62` approved catalog services without treating the 33-heading editorial summary as service removals.

---

## 4. `PHASE-02D-02` Implementation Status

- **`PHASE-02D-02A` (Completed):** Deterministic qualification engine in `sales_engine/research/company_qualification.py` (`assess_company_qualification`, `CompanyQualificationAssessment`, `QualificationEvidenceItem`), reusing `CompanyTier`, `BIMMaturity`, `StrategicRelevanceScorer`, `QualificationKnowledgeContract`, and multilingual vocabulary v1.0.0.
- **`PHASE-02D-02B` (Completed):**
  - Durable `company_qualification_assessments` table in `ResearchSnapshotStore` with idempotency, version history, and `STALE` detection.
  - Zero-LLM `evaluate_and_persist_company_qualification()` excluding rejected-domain snapshots (`DomainMigrationStore`) and `QUARANTINED` provider proposals, and preserving all `OPERATOR_APPROVED` / `OPERATOR_CORRECTED` fields.
  - Automatic post-research qualification trigger on `execute_company_analysis()` (`SUCCESS` with `reg_record`), plus authenticated `POST /sales/candidates/{candidate_id}/qualify-assess` (`Evaluate Company` / `Re-evaluate`), Candidate Detail `#company-qualification-card`, and Qualified Leads `qual_summary` badges (`NOT_EVALUATED`, `EVALUATED`, `INSUFFICIENT_EVIDENCE`, `STALE`, `OPERATOR_REVIEWED`) with zero GET-side DB writes and unchanged `Ready to Email` queue membership.
- **Next:** `PHASE-02E`.
