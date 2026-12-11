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

### 1.2 Tecnoengineering (`tecnoengineering.com`)
- **Candidate / Snapshot:** `cand:domain:tecnoengineering.com` / `snap_660d44eecbde4f08`
- **Verified Observations:**
  - `18/19` pages retrieved (`Remaining frontier=28`, `Discovered inventory=47`); `17` selected (`76,201` reported selected chars); `9` operator-approved fields.
  - Continue Crawl failure reference `diag_17e70dd4c6` (`WebsiteCrawlerV2.crawl_website` exception during `resume_snapshot_id` continuation; existing snapshot preserved intact).
  - `/privacy-policy/` (`10,910` chars) and `/clienti/` (`1,796` chars) both classified `LEGAL`; `/bim-revit/BIMObject` HTTP 404 (`FETCH_FAILED`); dedicated BIM/MEP evidence present; missing `CONTACT` coverage.
- **Future Acceptance Target:** Fix Continue Crawl continuation/retry safety, suppress legal/privacy boilerplate, fix `LEGAL` misclassification of `/clienti/`, and preserve `CONTACT` + BIM/MEP evidence.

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

### 1.6 Studio Alzati (`studioalzati.it`)
- **Candidate / Snapshot / Cycle:** `cand:domain:studioalzati.it` / `snap_90aea3f7e0564fe3` / `cyc_ad615ae7b508`
- **Verified Observations:**
  - `8` crawled (`FETCH_SUCCESS`), `3` selected, `5` discarded as exact duplicates; `483` reported selected chars (`88` visible text chars: Homepage `24`, Progettazione impianti `41`, Settore residenziale `23`, plus `395` chunk-header chars).
  - **Root cause:** Title-only extraction (`cleaned_text == <title>`, `compressed_raw_html=None`), causing 5 distinct pages sharing identical `<title>` strings to collide on `content_sha256` and be discarded as exact duplicates.
  - Missing `CONTACT` coverage; `Business Activities` missing; `5` operator-approved fields; Priority `C` hypothesis; Tier unverified.
- **Future Acceptance Target:** Distinguish `FETCH_SUCCESS` from empty/title-only extraction, add bounded JS-rendering fallback, and never treat extraction failure as genuine duplicate content.

### 1.7 B-Hive (`b-hive.fr`)
- **Candidate:** `cand:domain:b-hive.fr`
- **Verified Observations:** Redirect target `b-hive.group` rejected by cross-domain SSRF scope guard; `0` retrieved pages.
- **Future Acceptance Target:** Verified Canonical Domain Resolution and Website Migration preserving candidate identity, aliases, history, and SSRF protection.

### 1.8 GROUPE FAUCHÉ (`fauche.com`)
- **Candidate / Snapshot / Cycle:** `cand:domain:fauche.com` / `snap_6698599608b640b0` / `cyc_8de247c4c197`
- **Verified Observations:** `110` crawled (`65 SERVICES`, `6 CONTACT`, `39 OTHER`), `25` selected (`24 SERVICES`, `1 CONTACT`), `85` omitted; missing `ABOUT_COMPANY`; `79,555` chars; `3` chunks / `0` completed in reported failed HTTP 503 execution; `5` approved fields; Tier unverified.
- **Future Acceptance Target:** Guarantee `ABOUT_COMPANY` coverage alongside `SERVICES` and `CONTACT`.

### 1.9 Lylian Ollivier Architecte (`loarchi.com`)
- **Candidate / Snapshot / Cycle:** `cand:domain:loarchi.com` / `snap_3d58860ae7364dc8` / `cyc_a2714515006a`
- **Verified Observations:** `14` crawled, `13` selected (`5,559` chars: `11 OTHER`, `1 ABOUT_COMPANY`, `1 CONTACT`), missing `SERVICES` coverage; French classification benchmark; `1` chunk / `0` completed (`2/5` attempts, HTTP 503, `8,634` micro-USD potential exposure, `$0` confirmed); `5` approved fields.
- **Future Acceptance Target:** French engineering/architecture vocabulary and project-page classification on small sites.

---

## 2. Deferred Acceptance Items (Not Yet Owner-Verified in Operations)

1. Same-name legacy exclusion inconsistency between candidate list and candidate detail.
2. Historical reconciliation batch not yet owner-confirmed.
3. Live Gemini Resume and budget upgrade not yet fully verified.

---

## 3. PHASE-02K-03 Handoff Contracts (GitHub & Website Knowledge Synchronization)

- **Accessors (`sales_engine/knowledge/accessors.py`):** `build_frozen_context_ref`, `get_discovery_knowledge_context`, `get_crawler_relevance_context`, `get_research_evidence_context`, `get_email_generation_context`.
- **Source Provenance (`sales_engine/knowledge/models.py`, `store.py`, `importer.py`, `diff.py`):** Immutable `KnowledgeSnapshot` versions, 64-char SHA-256 source checksums, parent snapshot lineage, `approval_revision_id`, `KnowledgeDiff`, and active approved version lookup.

---

## 4. Phase 2 Engineering Requirements (`PHASE-02B`, `02C`, `02D-01`, `02D-02`)

### 4.1 `PHASE-02B` — Intelligent Crawler
- Verified canonical domain migration, safe alias and redirect resolution, preserving SSRF and robots policies.
- Durable continuation frontier, accurate exhausted-frontier status, retry of eligible failed URLs, and preservation of previous snapshots.
- Explicit content extraction quality separated from HTTP retrieval status; detection of empty or title-only text; bounded JS-rendering fallback design.

### 4.2 `PHASE-02C` — Intelligent Page Selection
- Exact and semantic deduplication without discarding unique useful evidence; never treat extraction failure as genuine duplication.
- Multi-label page classification with multilingual (`IT`/`EN`/`FR`/`DE`) service/project evidence, pyBIM knowledge-based relevance, and field-level evidence coverage.
- Legal-page fact extraction instead of sending full privacy boilerplate; minimum sufficient evidence selection; operator page inclusion/exclusion; transparent selection explanations.

### 4.3 `PHASE-02D-01` — Incremental Research
- `20+20` pages is an upper bound, not a mandatory target; reuse previously analyzed evidence and avoid unnecessary LLM calls.
- Do not dispatch low-quality or insufficient content merely because HTTP retrieval succeeded.
- Align UI Budget Panel `est_next_attempt_micro` in `backend/sales_ui/router.py` with Commit 69's `estimate_research_request_tokens` (`2500` output tokens + schema).

### 4.4 `PHASE-02D-02` — Company Qualification
- Retained roadmap (`docs/PHASE_02D_02_COMPANY_QUALIFICATION_ROADMAP.md`): `CompanyTier`, industry, scale, engineering capacity, BIM maturity, strategic fit, and service matching.
- Keep Tier, Priority, confidence, and strategic relevance independent; insufficient evidence must not become low relevance.

---

## 5. `PHASE-02K-04` Knowledge Consumer Integration Handoff

- **Approved Baseline:** `62`-service pyBIM Knowledge Base (`6` families, `3` packages; `34` ready, `18` phase1, `10` conditional) with `FrozenKnowledgeContextRef` per batch (no per-company website/GitHub fetches, no full 62-service Gemini prompt dumps).
- **Consumer Dependencies:**
  - `02B` Crawler Relevance -> `get_crawler_relevance_context`
  - `02C` Page Selection -> `get_crawler_relevance_context` + `get_research_evidence_context`
  - `02D-01` Research Extraction -> `get_research_evidence_context`
  - `02D-02` Company Qualification -> `get_research_evidence_context` + `DiscoveryStrategyProfile`

---

## 6. `PHASE-02A-06` — Discovery Strategy Benchmark (Executed on Synthetic/Documented Fixtures)

- **Report:** [PHASE_02A_06_DISCOVERY_BENCHMARK.md](file:///C:/Sales-AI-Dev/SalesAI/docs/PHASE_02A_06_DISCOVERY_BENCHMARK.md) (`sales_engine/discovery_v2/strategy_benchmark.py`, `v1.0.0`, `24` fixtures).
- **Measured Un-Tuned Results:** `TP=16, FP=0, TN=4, FN=0, NA=4` (`Precision=1.0, Recall=1.0` at `>=40`), `EN=90 / DE=82 / NL=82`, `DEDUP_DELTA=0`, `20/20` 5-language queries (`9` deduplicated, no `-software`).
- **Observed Quality Limitations:** (1) Multi-market `5x5` query plan exhausts `20`-query cap on first 2 intent groups; (2) IT/EN-heavy legacy scorer keywords give lower scores to `DE`/`NL` firms (`bm_03=46`); (3) `score=0` negative-evidence fixtures (`bm_11`, `bm_15`) share the `"Insufficient observed evidence"` reason string.

---

## 7. `PHASE-02B-01` — Intelligent Crawler Foundation & Extraction Quality (Next Mission)

1. Separate HTTP `FETCH_SUCCESS` from extraction quality (`EMPTY_BODY` / `TITLE_ONLY` — Studio Alzati).
2. Prevent false duplicate `content_sha256` discards on failed/title-only extraction.
3. Fix Tecnoengineering Continue Crawl unhandled exception (`diag_17e70dd4c6`) & durable frontier (`28` remaining URLs).
4. Add verified canonical domain migration (B-HIVE `b-hive.fr` -> `b-hive.group`) preserving SSRF/robots.
5. Bounded JS-rendering fallback & multilingual crawler relevance wiring.
