# Phase 2 Development Benchmark Register & Deferred Acceptance Items

## 1. Retained Real-World Research & Page-Selection Benchmarks

> Note: Entries below distinguish **Verified Observations** (recorded from prior operational snapshots/runs) from **Future Acceptance Targets** for upcoming Phase 2 work (`PHASE-02B/02C/02D`).

### 1.1 Ge-Group Srl (`ge-group.it`)
- **Candidate / Snapshot:** `cand:domain:ge-group.it` / `snap_9a06d8f3ca2d412c`
- **Verified Observations:**
  - Crawled: 95 pages; Selected: 25 pages (`23 SERVICES`, `1 ABOUT_COMPANY`, `1 CONTACT`); Omitted: 70 pages.
  - Both dedicated BIM MEP URLs omitted (`/soluzioni/efficienza-energetica/bim-mep/`, `/soluzioni/impianti/bim-mep/`).
  - Mechanical and electrical design pages omitted (`/soluzioni/impianti/progettazione-meccanica/`, `/soluzioni/impianti/progettazione-elettrica/`).
  - Four general news pages selected under `SERVICES`.
  - Estimated analysis payload/cost: `134,025` chars (`33,506` input tokens, `4,800` output tokens, `USD 0.022052`); `11` operator-approved fields.
- **Future Acceptance Target:** Prioritize core BIM/MEP/engineering capability pages over news noise without dropping `ABOUT_COMPANY`/`CONTACT`.

### 1.2 Tecnoengineering
- **Snapshot:** `snap_660d44eecbde4f08`
- **Verified Observations:** `18/19` pages retrieved; missing `CONTACT` coverage; legal/privacy noise present; relevant BIM and MEP evidence present.
- **Future Acceptance Target:** Suppress legal/privacy noise and preserve `CONTACT` + BIM/MEP evidence.

### 1.3 VINCI Construction
- **Verified Observations:** Unbalanced page selection and large analysis payload.
- **Future Acceptance Target:** Balanced category coverage within bounded incremental analysis context.

### 1.4 ei bim project S.r.l. (`eibimproject.com`)
- **Snapshot:** `snap_81ed95c51cb04650`
- **Verified Observations:** `24` selected pages (all `SERVICES`), homepage omitted, missing `ABOUT_COMPANY` and `CONTACT` coverage, interrupted multi-chunk analysis.
- **Future Acceptance Target:** Guarantee homepage/`ABOUT_COMPANY`/`CONTACT` coverage alongside reliable multi-chunk completion.

### 1.5 Leon Grosse (`leongrosse.fr`)
- **Verified Observations:** Multi-chunk reliability benchmark (6 planned chunks, repeated manual Resume after HTTP 503).
- **Future Acceptance Target:** Reliable bounded retry + Resume + adaptive budget continuity.

---

## 2. Deferred Acceptance Items (Not Yet Owner-Verified in Operations)

1. Same-name legacy exclusion inconsistency between candidate list and candidate detail.
2. Historical reconciliation batch not yet owner-confirmed.
3. Live Gemini Resume and budget upgrade not yet fully verified.

---

## 3. PHASE-02K-03 Handoff Contracts (GitHub & Website Knowledge Synchronization)

- **Accessors (`sales_engine/knowledge/accessors.py`):** `build_frozen_context_ref`, `get_discovery_knowledge_context`, `get_crawler_relevance_context`, `get_research_evidence_context`, `get_email_generation_context`.
- **Source Provenance (`sales_engine/knowledge/models.py`, `store.py`, `importer.py`, `diff.py`):** Immutable `KnowledgeSnapshot` versions, 64-char SHA-256 source checksums, parent snapshot lineage, `approval_revision_id`, `KnowledgeDiff`, and active approved version lookup.
