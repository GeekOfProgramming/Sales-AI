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

## 7. `PHASE-02B-01` — Intelligent Crawler Foundation & Extraction Quality (Completed)

### 7.1 Synthetic Studio Alzati-Style Reproduction (Before vs After)
> **Scope Note:** Real website `studioalzati.it` (`snap_90aea3f7e0564fe3`, `cyc_ad615ae7b508`) had `compressed_raw_html=None`, so no live crawl or JS-rendering assumption is made for the original site. The table below records the deterministic **synthetic Studio Alzati-style fixture** (8 HTTP 200 pages with empty `<body>` and title-only HTML: 5 sharing identical `<title>` + 3 distinct `<title>`s):

| Metric | Before (`v2.0`) | After (`PHASE-02B-01` / `v2.1`) |
| :--- | :--- | :--- |
| HTTP retrieval status | 8 `FETCH_SUCCESS` | 8 `FETCH_SUCCESS` (preserved) |
| Extraction quality status | None (treated as valid text) | 8 `TITLE_ONLY` (`is_ai_eligible=False`, `needs_recovery=True`) |
| False exact-duplicate discards | **5** (title hash collisions) | **0** (non-eligible pages never hash-deduplicated as duplicates) |
| AI-eligible pages / chunks | **3** pages (`88` body chars / `483` serialized chars) | **0** pages / **0** chunks (`has_usable_content=False`) |
| Gemini dispatch / budget impact | Dispatched to Gemini (wasted spend) | **Blocked pre-dispatch** (0 Gemini calls, 0 budget cycles, 0 reservations, 0 consumed nonces) |

### 7.2 Retained Unresolved Discovery Findings (`PHASE-02A-06` -> `PHASE-02F` Acceptance Requirements)
1. **5x5 intent starvation:** Default 5-query budget starves `project_partner` / `bim_outsourcing` / `strategic_alliance` intents unless budget/allocation is updated in `PHASE-02F`.
2. **Multilingual scoring imbalance:** Non-English (DE/FR/NL/IT) profiles score lower than English equivalents on identical capabilities due to remaining English-weighted signals; retain as `PHASE-02F` acceptance item.
3. **Negative vs insufficient evidence wording:** Ensure reason strings explicitly separate hard negative exclusions from insufficient evidence in `PHASE-02F`.

### 7.3 Next Missions (Crawler & Discovery Roadmap)
- **`PHASE-02B-02` (Completed — Durable Crawl Frontier & Continue Crawl Reliability):**
  - **Confirmed Defects Fixed (Synthetic Reproduction):**
    1. *Duplicate `evidence_id` UNIQUE constraint crash on Resume:* Prior `WebsiteCrawlerV2.crawl_website(..., resume_snapshot_id)` computed `EV_{len(page_evidences)+1:02d}` while omitting failed pages from `page_evidences`. When a prior snapshot had 18/19 retrieved pages + 1 HTTP 404 (matching Tecnoengineering's 18/19 shape), `EV_19` was already taken, causing an unhandled `sqlite3.IntegrityError` on the first newly fetched page. *(Note: the original Tecnoengineering `diag_17e70dd4c6` traceback is unavailable and not fabricated; this defect is independently confirmed via synthetic reproduction.)*
    2. *Missing snapshot ownership/existence validation* on `resume_snapshot_id`.
    3. *Ephemeral in-memory frontier* with no durable pending/retry/terminal state, no `HTTPError` status/`Retry-After` classification, and no per-candidate concurrency lock.
    4. *Redundant/unsafe snapshot replacement* on 0-new-page continuations.
  - **Synthetic Tecnoengineering-Style Results:** 18/19 retrieved + 1 HTTP 404 + 28 remaining frontier URLs -> `+20` continuation succeeds cleanly (`38` total retrieved, `8` remaining, child snapshot preserves `parent_snapshot_id`, 404 stays `TERMINAL_FAILURE` and is not auto-retried, second `+20` exhausts remaining `8` URLs cleanly into `frontier_exhausted`).
  - **Remaining Limitations:** Execution lock (`acquire_crawl_lock`) is process-local (appropriate for single-process local Sales-AI; multi-process deployment would require distributed locking); stale SQLite `RUNNING` runs are reclaimed after timeout on restart.
- **`PHASE-02B-03` (Completed — Canonical Domain Resolution & Verified Website Migration):**
  - **Synthetic B-HIVE-Style Reproduction (`synth-bhive.fr` -> `synth-bhive.group`, mocked DNS & HTTP; no live crawl claimed):**
    - *Before:* Cross-domain redirect blocked with generic 0-page error and no structured review workflow; naive suffix matching risked deceptive host acceptance; exclusions did not check approved aliases.
    - *After:* Cross-domain redirect (`HTTP 301`) is safely blocked without fetching the destination and automatically recorded as a `PROPOSED` migration (`DomainMigrationStore`). Weak evidence (name/address/branding alone) or contradictions are rejected; target-domain collisions enter `COLLISION_PENDING` without silent merge. After explicit authenticated operator approval with strong legal/VAT corroboration, `synth-bhive.fr` is preserved as `HISTORICAL_ALIAS`, `synth-bhive.group` becomes `ACTIVE_CANONICAL`, stable `candidate_id` / `official_website` / snapshots / checkpoints / cumulative budget cycles / alias-aware exclusions remain intact, and a subsequent crawl runs cleanly against `synth-bhive.group` with independent `robots.txt` and SSRF enforcement.
  - **Remaining Limitations:** Multi-part public suffix coverage uses an embedded deterministic list (no live PSL download); any future target-side verification fetch remains explicitly separate and operator-authorized.
- **`PHASE-02B-04` (Completed — Bounded Content Recovery & Multilingual Crawl Relevance):**
  - **Implemented vs Prepared:**
    - *Active in Runtime:* Safe static content recovery (`attempt_static_content_recovery` for JSON-LD, static `__NEXT_DATA__`/`application/json` islands, and non-nag accessible `<noscript>` — zero JS execution), bounded `BoundedContentRecoveryService`, and live multilingual frontier prioritization (`resolve_frozen_crawl_context` -> `FrozenKnowledgeSession.get_crawler_context()` + `VocabularyConsumerAdapter.analyze_for_page_selection()` across IT/EN/DE/FR/NL with 55 canonical concepts & 62 approved services).
    - *Disabled by Security Prerequisite:* Local Playwright browser rendering remains **disabled by default** (`DISABLED_BY_POLICY` / `DISABLED_SECURITY_PREREQUISITE`) because Playwright URL/hostname interception alone cannot guarantee connection-time DNS rebinding or WebSocket/service-worker socket enforcement without an OS/proxy-level connection-pinning guard. Browser-adapter tests are explicitly labeled **mocked**.
  - **Synthetic Six-Company Benchmark Fixtures (No Live Crawl Claimed):**
    - *Studio Alzati-style:* Static embedded JSON/JSON-LD recovery restores `CONTENT_VALID` with 0 JS; pure JS-shell stays `RENDERING_SUSPECTED` when rendering is disabled and recovers cleanly under mocked bounded renderer without duplicate loops.
    - *Tecnoengineering-style:* Engineering/BIM URLs outrank `/privacy` boilerplate while preserving durable continuation frontier.
    - *GE-Group-style:* BIM MEP / discipline URLs receive vocabulary + pyBIM service boosts without requiring BIM terms for other engineering pages.
    - *Lylian Ollivier-style:* French `/agence`, `/realisations`, `/ingenierie` score high across IT/EN/DE/FR/NL.
    - *Proget Impianti-style:* Repeated geographic service slugs (`/servizi-milano`..`/servizi-brescia`) are demoted once >=3 exist so `/progetti`, `/certificazioni`, and `/lavora-con-noi` are not starved.
    - *B-HIVE-style:* Approved canonical domain scope and destination `robots.txt`/SSRF rules preserved.
  - **Retained Governance Acceptance Items (from `02B-03`):** Alias-aware DNC/suppression, duplicate Discovery prevention, prior outreach history matching, and commercial restrictions across historical and approved aliases remain tracked as explicit Phase 2 acceptance requirements.
- **`PHASE-02C-01` (Completed — Intelligent Page Selection, Content Deduplication & Field-Level Evidence Coverage):**
  - **Implemented Selection Algorithm (`sales_engine/research/intelligent_page_selector.py`, wired into `company_analysis_service.py`):** Multi-label IT/EN/DE/FR/NL classification grounded in body evidence (`VocabularyConsumerAdapter`, 55 concepts, 62 services), deterministic exact + near-duplicate detection (4-word Jaccard + geo-template rule with multilingual safety and unique-fact preservation), 13-field + 7 future `02D-02` qualification coverage matrix (separating `POTENTIAL_EVIDENCE` from `OPERATOR_APPROVED`), greedy minimum-sufficient selection, and deterministic `selection_plan_fingerprint` freshness validation with exact preview/execution parity (Commit 69 cost estimator preserved).
  - **Synthetic Six-Company Benchmark Results (Controlled Synthetic Fixtures — Not Claimed as Live Improvement):**
    - *Proget Impianti-style (20 geo-service pages + projects + certifications + careers + contact + about):* Legacy rigid selector filled `25/25` slots (including redundant geo-service templates) -> `02C-01` collapses redundant geo-templates (retaining any with unique facts), cuts selected pages and input tokens substantially, and ensures `PROJECTS`, `CERTIFICATIONS`, `CAREERS`, `CONTACT`, and `ABOUT_COMPANY` are all covered.
    - *GE-Group-style:* BIM/MEP/mechanical/electrical service pages beat generic news; generic news demoted/omitted once core coverage is met.
    - *Tecnoengineering-style:* Clients/references & legal ID facts selected while privacy-heavy GDPR boilerplate is demoted.
    - *EI BIM Project-style:* Avoids all-`SERVICES` selection when identity/contact evidence exists.
    - *Lylian Ollivier-style:* French multi-label (`ABOUT_COMPANY`, `SERVICES`, `PROJECTS`, `CONTACT`) classified accurately across languages.
    - *Studio Alzati-style:* 02B-01 gate retained — title-only pages remain ineligible (`0` selected, `0` paid calls).
  - **Retained Unresolved Phase 2 Items (Carry-Forward):**
    1. Discovery query-budget imbalance (`5x5` intent starvation -> `02F`).
    2. Multilingual Discovery scoring imbalance -> `02F`.
    3. Negative vs insufficient evidence wording -> `02F`.
    4. Alias-aware DNC/suppression, duplicate Discovery prevention, and prior outreach history matching across domain aliases.
    5. Process-local crawl concurrency lock limits (single-process local server).
    6. Embedded multi-part public suffix list limitations.
    7. Local browser rendering disabled pending OS/proxy connection-time DNS-pinning guard.
    8. Historical uncertain financial exposure and replay restrictions (`02R-02E` / Commit 69).
- **`PHASE-02C-02` (Completed — Operator Page Selection Controls & Selector Acceptance):**
  - **Confirmed `02C-01` Defects Fixed:**
    1. *Coverage Inflation:* `map_page_to_field_coverage()` previously added `company_name`, `official_website`, and `priority_*` unconditionally/broadly, inflating synthetic predicted coverage (`12/13` on `542` chars). Fixed by separating `EXPLICIT_FACT`, `BODY_SUPPORTED_POTENTIAL`, `URL_TITLE_POTENTIAL`, `OPERATOR_APPROVED`, `CONTRADICTORY_POTENTIAL`, and `MISSING`, counting only body-supported/approved evidence in `covered_fields_count`.
    2. *Near-Duplicate Project-Name Preservation:* Added `_PROJECT_ENTITY_RE` / `_EXPLICIT_CLIENT_PROJECT_RE` anchors (`anchors["projects_and_clients"]`) so template-similar project pages with distinct project names, clients, or locations are **never** collapsed as near-duplicates.
  - **Operator Controls, Versioning & Execution Parity:**
    - Additive `research_page_selections` table in `ResearchSnapshotStore` (bound to `candidate_id`, `snapshot_id`, `snapshot_checksum`, `evidence_ids`, `content_fingerprints`, `selection_policy_version`, `selection_plan_fingerprint`, `knowledge_provenance`, `operator_id`; zero GET-side DB mutations).
    - Authenticated + CSRF-protected `POST /sales/candidates/{candidate_id}/research/selection` (`save` / `restore` / `clear`) enforces extraction-quality eligibility (blocks `TITLE_ONLY`/`EMPTY_BODY`/external URLs), candidate/snapshot ownership, governance blocks, and hard page/char limits with zero budget reservations.
    - `execute_company_analysis` loads active saved selections and revalidates `expected_selection_fingerprint` + `snapshot_checksum` immediately before dispatch (fail-closed on stale/tampered/0-page selections with 0 nonces consumed, 0 budget reservations, 0 provider calls).
  - **Remaining Limitations:** Authenticated functional UI QA was verified via FastAPI `TestClient` (not a real Chromium browser); all prior Phase 2 carry-forward items (Discovery `5x5`/multilingual/reason wording, alias-aware DNC/Discovery/outreach, process-local crawl locks, embedded PSL, disabled browser rendering, historical uncertain exposures) and `PHASE_02M_MULTI_PROVIDER_ROADMAP.md` remain retained.
- **`PHASE-02M-02` (Completed — Unified Six-Provider LLM Gateway & Explicit Model Routing, Mock Verified Only):**
  - Implemented `sales_engine/llm_gateway/six_provider_registry.py` (`SIX_PROVIDER_SPECS`, `MODEL_CAPABILITY_CATALOG`, `MultiProviderCooldownManager`, `validate_provider_model_admission`, `build_six_provider_gateway`) and wired `company_analysis_service.build_analysis_gateway` to route all 6 providers explicitly (`OpenAIProvider` for Gemini/Groq/OpenAI/OpenRouter/NVIDIA; native `CohereProvider` v2 for Cohere).
  - Hardened `openai_provider.py` with OpenRouter `allow_fallbacks=false`, `require_parameters=true`, `data_collection="deny"`, normalized upstream provenance (`actual_model`, `actual_upstream_provider`, `usage_certainty`), and refusal of silent strict-schema downgrades.
  - All non-Gemini providers remain fail-closed for live dispatch (`LIVE_VERIFICATION_PENDING` / `COMMERCIAL_ACTIVATION_BLOCKED`) until owner entitlement, pricing, and commercial-use prerequisites are verified; zero live provider calls were made.
- **`PHASE-02M-03` (Completed — Provider-Aware Budget, Pricing, Quota & Financial Governance):**
  - Added `ADVANCED_MULTI_AI` (`USD 0.150` / `150,000` micro-USD) to `research_budget.py` (preserving `STANDARD` `$0.010`, `EXTENDED` `$0.025`, `DEEP` `$0.050`, and global `$1.00/day`, `$15.00/mo`, `$0.10/req`), versioned `ModelPricing` + strict no-Gemini-fallback lookup in `pricing_config.py`, and `sales_engine/llm_gateway/provider_governance.py` (`ProviderAccountConfig`, `SixDimensionUsageRecord`, `ProviderQuotaStore`, `evaluate_pre_dispatch_admission`, `build_admin_providers_view`).
  - **Selector Regression Check (`Mission 11`):** Replaced `02M-02`'s `body[:2500]` truncation in `intelligent_page_selector.py` with `_build_section_aware_vocab_sample` (head + middle + tail + fast full-page signal-sentence scan) + `(sha256(body), VOCABULARY_VERSION)` cache — restoring 100% late-page/mid-page/end-of-page engineering, project, certification, and team evidence capture while keeping repeated classification sub-millisecond. No separate `02C-03` blocker required.
  - **Historical Exposure Preservation:** Retained `FAYAT`, `BRAWO`, `GROUPE FAUCHE`, `LYLIAN OLLIVIER`, `BAMA Studio`, and `PROGET IMPIANTI` (`cyc_63e7ec2e7b1c`, `USD 0.009604` uncertain exposure) untouched; all prior Phase 2 carry-forward items preserved.
- **`PHASE-02M-04` (Next — Provider & Model Selection UI):** Administration `AI Providers & Models` page, Research Review 6-provider controls (default `Gemini` + `Missing Fields`), and Discovery `Brave` + `Hybrid` controls.

---

## 8. `PHASE-02M-01` — Multi-Provider Roadmap & `PROGET IMPIANTI` Benchmark

- **Multi-Provider Roadmap:** See [PHASE_02M_MULTI_PROVIDER_ROADMAP.md](PHASE_02M_MULTI_PROVIDER_ROADMAP.md) (`02M-01` through `02M-06` covering Google Gemini, GroqCloud, OpenAI, OpenRouter, Cohere, and NVIDIA NIM).

### 8.1 `PROGET IMPIANTI` Operational Benchmark (`cand:domain:progetimpianti.it`)
- **Snapshot:** `snap_8e08eb276bd34565`
- **Crawl & Selection:** `63` crawled, `25` selected, `38` omitted (`101,101` serialized characters: `4` `ABOUT_COMPANY`, `20` `SERVICES`, `1` `CONTACT`).
- **Execution Outcome:** `3` planned chunks, `0` completed; **HTTP 503** with `Cooldown=True`.
- **Financial State:** Confirmed cost `USD 0.000000`; Uncertain exposure `USD 0.009604`; Full estimate `USD 0.027826`.
- **Selection Quality Observation:** `20` `SERVICES` slots were consumed by repeated geographic service pages, while high-value `PROJECTS`, `CERTIFICATIONS`, and `CAREERS` pages were omitted — motivating geographic/template deduplication and category quota balancing alongside multi-provider manual fallback (`PHASE-02M`).

---

## 9. Studio Termotecnico Ing. Gaetano Trovato (`PHASE-02B-05A` / `PHASE-02B-05B`)

- **Company:** Studio Termotecnico Ing. Gaetano Trovato
- **Candidate ID:** `cand:domain:studiotermotecnicotrovato.it` (must remain stable across domain corrections)
- **Incorrect Initial Domain:** `studiotermotecnicotrovato.it`
- **Operator-Identified Correct Website:** `https://studioingtrovato.it/`
- **Confirmed Defects (`PHASE-02B-05A`):**
  1. Saving `official_website` in Lead Register only populated `cand.company_domain` when empty; it could not correct an existing `company_domain` or update crawler scope.
  2. `DomainMigrationStore` previously required an observed HTTP redirect (`record_observed_cross_domain_redirect`) and lacked an operator-initiated manual domain correction action (`WRONG_INITIAL_DOMAIN` vs `VERIFIED_MIGRATION`), causing incorrect initial domains to be treated as trusted aliases if migrated.
  3. `analyze_candidate_snapshot_action` compared `target_snapshot.canonical_domain != cand.company_domain`, which could reject snapshots crawled on a migrated `ACTIVE_CANONICAL` domain; wrong-domain snapshots also remained visible in Research Review and eligible for `Continue Crawl`.
- **Resolution (`PHASE-02B-05B`):**
  - Added `Change Official Domain` UI button + confirmation modal in Candidate Detail and Research Review (prefilling mismatched `official_website` proposals without auto-applying).
  - Added authenticated, CSRF-protected `POST /sales/candidates/{candidate_id}/change-domain` backed by `DomainMigrationStore.apply_manual_domain_correction()`, enforcing SSRF/hostname validation, target-domain collision checks, and `INCORRECT_REJECTED` vs `HISTORICAL_ALIAS` semantics.
  - Updated `crawl_candidate_website_action`, `Continue Crawl`, `analyze_candidate_snapshot_action`, `save_research_page_selection_action`, `company_research_review`, and `validate_research_finalization` to enforce authorized canonical domain compatibility while preserving `candidate_id`, approved fields, outreach history, snapshots, and budget exposure.

---

## 10. `PHASE-02M-04` Provider & Model Selection UI + Runtime Admission Integration

- **Runtime Admission Wiring:** Wired `evaluate_pre_dispatch_admission()`, `ProviderAccountStore`, and `ProviderQuotaStore` directly into `execute_company_analysis()`, and unified `estimate_analysis_preflight()` onto `get_strict_model_pricing()` + `compute_provider_request_estimate_micro_usd()` (unknown pricing renders `UNKNOWN`, never `$0.00` or Gemini fallback).
- **UI Surfaces Added:**
  - Administration `AI Providers & Models` (`/sales/admin/ai-providers`): all 6 providers, redacted credentials, `UNKNOWN` states, 6-dimension usage, blocking reasons, draft vs. active policy persistence.
  - Research Review: 6 provider buttons + synchronized dropdowns, 4 research modes, 4 budget tiers (`$0.010`–`$0.150`), read-only `/research/preview-estimate`, failure/switching banner.
  - Discovery & Strategy: Search Engine (`Brave Search`), Analysis Provider/Model, Assessment Mode (`LOCAL` active; `HYBRID`/`AI_ASSISTED` live fail-closed), Dry Run zero-cost preservation.
- **QA & Limitations:** Verified via authenticated FastAPI `TestClient` + mocked providers; live browser click-through deferred; non-Gemini providers remain commercially inactive. Next: `PHASE-02D-01` (Incremental Budget-Aware Research, 20+20 ceilings).

---

## 11. `PHASE-02D-01` Incremental Budget-Aware Research & Durable Evidence Coverage

- **Incremental Plan Semantics:** Two bounded stages (`INITIAL <= 20` pages, `SUPPLEMENTARY <= 20` additional pages, `<= 40` distinct pages total) persisted in `research_plans` (`plan_version = 2026-12-12.02d01.v1`). Minimum-sufficient selection avoids padding small sites.
- **Field Coverage & Stopping Rules:** `compute_actual_field_coverage()` distinguishes `OPERATOR_APPROVED`, `EXPLICIT_EXTRACTED_FACT`, `BODY_SUPPORTED_POTENTIAL`, `URL_TITLE_POTENTIAL`, `CONTRADICTORY_EVIDENCE`, `UNSUPPORTED_AI_CLAIM`, and `MISSING_EVIDENCE`. `MISSING_FIELDS` stops early with 0 dispatch when target fields are already sufficient.
- **Provider-Aware Chunk Planning & Durable Checkpoints:** `plan_provider_aware_chunks()` enforces context window, schema/prompt overhead, and `$0.10/req` ceiling without silent fact omission. `analysis_chunk_checkpoints` stores `plan_id`, `batch_stage`, `evidence_ids_json`, `requested_fields_json`, and `request_fingerprint` so compatible checkpoints reuse cleanly and incompatible tasks never falsely reuse results.
- **Per-Attempt Atomic Admission & Budget Panel Alignment:** Every outbound attempt (including internal retries) enforces `ProviderQuotaStore.reserve_quota_slot()` (`BEGIN IMMEDIATE`), `ResearchBudgetStore.reserve_attempt()`, and global `BudgetLedger.reserve()`. Removed legacy `avg_chunk_chars/4+500` / `1500` output-token fallback in `router.py` so Budget Panel and `estimate_analysis_preflight()` match `compute_provider_request_estimate_micro_usd()` identically.
- **Synthetic Benchmark Metrics:**
  - Large 65-page fixture (`GE-GROUP`/`PROGET` scale): `<= 20` initial + `<= 20` supplementary (`<= 40` total, zero overlap).
  - Small 4-page fixture (`LYLIAN` scale): `<= 4` pages selected (no padding).
  - Title-only 6-page fixture (`STUDIO ALZATI` scale): `0` paid dispatches.
  - Partial/resume 3-page fixture (`EI BIM` scale): `1` initial call, `0` calls on identical resume, `1` fresh call on incompatible `MISSING_FIELDS` target.
- **QA & Limitations:** `31 passed, 0 failed` across 7 isolated QA suites (`TestClient` + mocked providers; live browser QA deferred). Next: `PHASE-02M-05`.

---

## 12. `PHASE-02M-05` Multi-Provider Research, Field-Level Completion & Cross-Verification

- **Four Active Modes & Provider Switching:** Implemented `FULL_RESEARCH`, `MISSING_FIELDS`, `SELECTED_FIELDS`, and `CROSS_VERIFICATION` in [multi_provider_research.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/research/multi_provider_research.py) and `company_analysis_service.py`, with explicit provider switching across the same saved snapshot and single cumulative budget cycle (no recrawl, no auto-fallback, no cycle reset).
- **Field Proposals & Consolidation:** Added `provider_field_proposals` table in `ResearchSnapshotStore`, identical-source deduplication (`(source_url, source_content_sha256)`), conflict detection (`CONFLICTING_VALUE` without model voting), cross-verification outcomes (`SUPPORTED`, `CONTRADICTED`, `INSUFFICIENT_EVIDENCE`, `UNVERIFIABLE`), and explicit `/research/accept-proposal` UI action.
- **Retained Open Items:** Native Gemini live verification, non-Gemini account entitlements, real browser UI QA, `AI_ASSISTED`/`HYBRID` Discovery runtime, selector late-page coverage, browser rendering security blocker, alias-aware governance checks, and historical financial exposure remain explicitly tracked. Next: `PHASE-02D-02`.

---

## 13. `PHASE-02D-02A` Intelligent Company Qualification Core

- **Module:** [company_qualification.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/research/company_qualification.py) (`assess_company_qualification`, `CompanyQualificationAssessment`, `QualificationEvidenceItem`).
- **Reused Contracts:** `CompanyTier` / `BIMMaturity` (`sales_engine/candidates/models.py`), `score_strategic_relevance` (`40/30/20/5/5/0` weights), `QualificationKnowledgeContract` (62 services / 6 families / 3 packages, excluding withdrawn services), and multilingual vocabulary v1.0.0 (`IT/EN/DE/FR/NL`).
- **Evidence & Uncertainty Semantics:** Preserves `CompanyTier.unknown` and `BIMMaturity.unknown` when scale/BIM evidence is absent; never invents headcount, revenue, or outsourcing demand; keeps `company_tier`, `strategic_relevance_score`, and `priority_recommendation` distinct; never auto-rejects or auto-approves (`auto_decision_applied=False`).

---

## 14. `PHASE-02D-02B` Company Qualification Runtime & UI Integration

- **Persistence & Idempotency:** Added `company_qualification_assessments` in [research_store.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/research/research_store.py) with evidence/knowledge/strategy/vocabulary versioning, idempotent reuse on unchanged evidence, and `STALE` transition on snapshot/domain changes.
- **Runtime & UI Integration:** Wired `evaluate_and_persist_company_qualification()` after completed eligible `execute_company_analysis()` runs, added zero-LLM `POST /sales/candidates/{candidate_id}/qualify-assess` + `#company-qualification-card` in Candidate Detail, and added compact `qual_summary` badges (`NOT_EVALUATED`, `EVALUATED`, `INSUFFICIENT_EVIDENCE`, `STALE`, `OPERATOR_REVIEWED`) in Qualified Leads without altering `Ready to Email` queue filtering or performing GET-side DB writes.

---

## 15. `PHASE-02E` Research Commits & Evidence/Cost Traceability

- **Research Commit Projection ([research_commits.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/research/research_commits.py)):** Read-only reconstruction joining `company_analysis_records`, `analysis_chunk_checkpoints`, `analysis_chunk_attempts`, `research_plans`, `page_evidences`, `provider_field_proposals`, `research_budget_cycles`, `research_attempt_reservations`, and `company_qualification_assessments` with zero competing ledgers and zero cross-ledger double counting.
- **Additive Schema ([research_store.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/research/research_store.py)):** Added 17 nullable traceability columns on `company_analysis_records` via idempotent `_ensure_commit_columns()` (`research_commit_id`, `plan_id`, `batch_stage`, `research_mode`, `transport`, `operator_id`, fingerprints, versions, and planned/dispatched evidence arrays) with zero historical backfill; legacy rows render explicitly as `LEGACY / INCOMPLETE METADATA` with `UNKNOWN` usage/billing.
- **History UI & QA ([company_research_review.html](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/templates/company_research_review.html), [test_research_commits_traceability_02e.py](file:///C:/Sales-AI-Dev/SalesAI/tests/test_research_commits_traceability_02e.py)):** Read-only `#research-commits-history` panel with provider/mode/status filters, expandable evidence URLs/excerpts, credential redaction, and Playwright `msedge` fixture verification (`7 passed, 1 warning`).

---

## 16. `PHASE-02M-06A` Six-Provider Benchmark Foundation (Mock-Verified Only)

- **Foundation ([provider_benchmark.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/research/provider_benchmark.py), [PHASE_02M_06_PROVIDER_BENCHMARK.md](file:///C:/Sales-AI-Dev/SalesAI/docs/PHASE_02M_06_PROVIDER_BENCHMARK.md)):** `8` frozen synthetic fixtures (`IT/EN/DE/FR/NL`), configurable deterministic scoring (`25/25/15/10/10/10/5`), six-provider readiness matrix (`IMPLEMENTED` / `MOCK_VERIFIED` / `LIVE_VERIFICATION_PENDING` / `COMMERCIAL_ACTIVATION_BLOCKED`), no mocked provider ranking (`ranking_published=False`), and `PHASE-02M-06B` live bounds (`max_output_tokens=1200`, `max_requests=8`, unauthorized).
- **Billing Certainty Fix ([research_commits.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/research/research_commits.py)):** Ensured `CONFIRMED` reservation settlement (`confirmed_micro_usd`) populates `paid_equivalent_cost_usd` while `actual_billed_cost_usd` remains `UNKNOWN` unless explicit provider billing evidence exists.

---

## 17. `PHASE-02F-01` Discovery Strategy Quality Closeout

- **Query Budget Balance ([strategy_query_builder.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/discovery/strategy_query_builder.py)):** Replaced priority-skewed sorting (`potential_engineering_customers: 16`, `technical_bim_partners: 4`, 3 intents starved; `France: 9`, `dedup: 9`) with round-robin market-rotated interleaving and `Netherlands -> nl` native hint: `5` intent groups x `4` queries, `5` markets x `4`, `5` languages x `4`, `0` duplicates (`20/20`).
- **Multilingual Scoring & Evidence Wording ([strategic_scorer.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/discovery_v2/strategic_scorer.py)):** Applied canonical `IT/EN/DE/FR/NL` vocabulary matches (`engineering_discipline`, `bim_digital_capability`, `commercial_capacity`) and `/kontakt`/`/impressum` contact detection (`bm_03_multidisciplinary_de`: `46 -> 87`; `bm_24_equiv_mep_nl`: `82 -> 87`; `P=1.0, R=1.0, FP=0, FN=0`). Separated observed negative/negated evidence (`bm_11`, `bm_15`) from `Insufficient observed evidence` (`bm_17`).

---

## 18. `PHASE-02F-02` Hybrid & AI-Assisted Discovery Runtime Integration

- **Hybrid Assessor ([hybrid_discovery.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/discovery_v2/hybrid_discovery.py)):** Implemented `estimate_hybrid_discovery_preflight()` and `assess_candidate_hybrid()` supporting `LOCAL`, `AI_ASSISTED`, and `HYBRID` modes, preserving deterministic `score_candidate_strategically()` as baseline, enforcing `evaluate_pre_dispatch_admission()`, failing closed on missing credentials/unknown pricing/blocked providers (zero silent `LOCAL` fallback), and never auto-excluding on missing evidence.
- **Orchestrator & UI ([scope.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/discovery_v2/scope.py), [router.py](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/router.py), [test_hybrid_discovery_runtime_02f02.py](file:///C:/Sales-AI-Dev/SalesAI/tests/test_hybrid_discovery_runtime_02f02.py)):** Wired `assessment_mode` into `DiscoveryRunner.run()` and `/sales/discovery/run` Dry Run preview + live pre-dispatch admission gate (`9 passed, 1 warning`, mocked provider/Brave).

---

## 19. `PHASE-02F-03B-01` Hybrid Discovery Financial Safety (P0 Closed)

- **Discovery Authorization ([hybrid_discovery.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/discovery_v2/hybrid_discovery.py)):** Added `DiscoveryBudgetStore` (`discovery_ai_authorizations`, `discovery_ai_reservations`) bound to `run_id`, `operator_id`, `provider_id`, `model_id`, `transport`, `assessment_mode`, `config_fingerprint`, and explicit `max_authorized_micro_usd` (no default cap invented; zero `research_budget_cycles` consumption).
- **Per-Attempt Call Chain & Atomic Reservations:** `estimate_hybrid_discovery_preflight()` -> `ProviderQuotaStore.reserve_quota_slot()` -> `BudgetLedger.reserve()` (`$1.00/day, $15.00/mo, $0.10/req`) -> `DiscoveryBudgetStore.reserve_attempt()` (`BEGIN IMMEDIATE`, rollback on partial failure, no DB transaction open during `gw.generate(req)`, `retry_budget_check` blocks unreserved retries).
- **Settlement & Crash Safety:** `CONFIRMED` on valid usage, `RELEASED` only on confirmed pre-dispatch failure, `UNCERTAIN` on timeout/503/missing usage (preserved across restarts; `actual_billed_cost_usd` remains `UNKNOWN`). Single-worker (`--workers 1`) local execution remains required due to process-local locks/cooldowns.
- **QA ([test_hybrid_discovery_financial_safety_02f03b01.py](file:///C:/Sales-AI-Dev/SalesAI/tests/test_hybrid_discovery_financial_safety_02f03b01.py)):** `6 passed, 1 warning` (`02F-03B-01` + `02F-02`, mocked counting transports).

---

## 20. `PHASE-02F-03B-02` Alias-Aware Identity Governance (P1 Closed)

- **Authoritative Resolver ([domain_migration.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/research/domain_migration.py)):** Added `resolve_trusted_identity()` and `expand_trusted_domains()` on `DomainMigrationStore`, recognizing `ACTIVE_CANONICAL` + `HISTORICAL_ALIAS` (`is_active=1`) as trusted company domains while excluding `INCORRECT_REJECTED` and refusing ambiguous multi-candidate links.
- **Runtime Paths Wired:**
  - [candidate_store.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/candidates/candidate_store.py): `get_candidate_by_domain()` (Discovery duplicates), `get_or_create_candidate()` (guards migrated `candidate_id` against reuse by unrelated entities on rejected domains), and `get_historical_outreach_for_candidate()` (prior outreach across trusted aliases).
  - [exclusion_store.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/candidates/exclusion_store.py): `get_active_exclusion()` and `restore_company_detailed()` across trusted aliases while isolating `INCORRECT_REJECTED`.
  - [suppression_store.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/sending/suppression_store.py) & [router.py](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/router.py): `is_suppressed()`, `check_authoritative_suppression()`, and `evaluate_candidate_readiness()` (Qualified Leads / Draft readiness) propagate domain-wide DNC across trusted aliases without broadening recipient-specific suppressions.
- **QA ([test_alias_identity_governance_02f03b02.py](file:///C:/Sales-AI-Dev/SalesAI/tests/test_alias_identity_governance_02f03b02.py)):** `13 passed, 1 warning` across `02F-03B-02`, `02B-03`, `02B-05B`, and Qualified Leads suites. Next: `PHASE-02F-04`.


---

## 21. `PHASE-02F-03C` Company & Email Lookup Readiness + Phase 3 Follow-Up Roadmap

- **Existing Search Audit:** `/sales/candidates?q=` only searched `company_name`, `company_domain`, and `candidate_id`; `/sales/leads` excludes previously contacted companies from `Ready to Email`; `/sales/mail-operations` only browses raw mailbox messages without unified outreach summary or Candidate Detail linking.
- **Read-Only Company & Email Finder ([company_email_finder.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/candidates/company_email_finder.py), [company_finder.html](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/templates/company_finder.html), [router.py](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/router.py), [candidates.html](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/templates/candidates.html)):** Added authenticated `GET /sales/finder` supporting exact recipient email, company name, current canonical domain, trusted historical alias (`HISTORICAL_ALIAS`, excluding `INCORRECT_REJECTED`), RFC `Message-ID`, and subject lookup. Summarizes deduplicated confirmed outreach events (`mailbox_messages`, `historical_sent_emails`, `historical_outreach_events`, `manual_outreach_log`), excludes unsent/exported drafts, preserves `UNKNOWN` reply status when unverified, and links directly to `/sales/candidates/{candidate_id}`.
- **Phase 3 Roadmap Registered:** [PHASE_03_FOLLOWUP_OUTREACH_ROADMAP.md](file:///C:/Sales-AI-Dev/SalesAI/docs/PHASE_03_FOLLOWUP_OUTREACH_ROADMAP.md) documents future Follow-Up Outreach Management (reply detection, bounce tracking, follow-up eligibility, Register.it-compatible follow-up draft generation).
- **QA ([test_company_email_finder_02f03c.py](file:///C:/Sales-AI-Dev/SalesAI/tests/test_company_email_finder_02f03c.py)):** `5 passed, 1 warning` across `02F-03C` and `02F-03B-02`. Next: `PHASE-02F-04`.


---

## 22. `PHASE-02F-04` / `PHASE-02F-04B` Integrated Browser Acceptance & Closure

- **Isolated Dev Acceptance (`127.0.0.1:8001`, Playwright `channel="msedge"`, synthetic DBs, mocked HTTP/SSRF):** Verified Discovery Strategy (`LOCAL`/`AI_ASSISTED`/`HYBRID`), Candidate Identity & Manual Official Domain Correction, Research Review (`UNCERTAIN` exposure), Company Qualification & Qualified Leads, Company & Email Finder, and AI Administration (`6` providers).
- **Commit 69 -> Phase 2 Migration Validation:** `MIGRATION_ACCEPTANCE_PASSED` (`fk_errors=0`, repeated initialization clean, approved fields, historical outreach, and `UNCERTAIN` exposure preserved).
- **Targeted Closure Fix ([company_research_review.html](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/templates/company_research_review.html), [test_company_research_review_js_02f04b.py](file:///C:/Sales-AI-Dev/SalesAI/tests/test_company_research_review_js_02f04b.py)):** Guarded `rrRefreshPreview()` DOM elements when no crawl snapshot exists (`TypeError: Cannot set properties of null (setting 'value')` eliminated). Verified `4 passed, 1 warning` (`02F-04B` JS guard + `02F-03B-01` HYBRID financial safety) and `0` console/page/HTTP `401`/`404`/`5xx` errors on Edge browser recheck (exit code `0`).


---

## 23. `PHASE-02-DEPLOY-02B` Historical Email Schema Compatibility & `WORKSPACE-RELOCATION-01`

- **P1 Blocker Closed ([company_email_finder.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/candidates/company_email_finder.py), [test_company_email_finder_02f03c.py](file:///C:/Sales-AI-Dev/SalesAI/tests/test_company_email_finder_02f03c.py)):** Adapted `search_companies_and_emails()` to the real `historical_sent_emails` schema (`to_address`, `recipient_emails_json`, `from_address`, `matched_company_name`), normalizing multi-recipient JSON lists, ignoring malformed JSON tokens without `@`, and preserving `ACTIVE_CANONICAL`/`HISTORICAL_ALIAS`/`INCORRECT_REJECTED` isolation, deduplication, and `UNKNOWN` reply status (`5 passed, 1 warning`).
- **Real-Schema Clone Acceptance:** Verified `/sales/finder`, `/sales/finder?q=pybim`, historical recipient, company name, and domain lookups on a migrated clone of `phase02_predeploy_20261215_161437_UTC` with identical protected-row SHA-256 fingerprints (`1460` candidates, `609` historical emails) and unchanged recovery hashes.
- **Post-Deployment Milestone Registered (`WORKSPACE-RELOCATION-01`):** Manual owner relocation after Phase 2 deployment and before Phase 3 development to parent `C:\Sales-AI-Workspace`, preserving child directories `Sales-AI`, `Sales-AI-Dev`, and `Sales-AI-Recovery`.


---

## 24. `PHASE-02-OPS-02` Targeted Operational Corrections & Relocation Readiness

- **OP-03 (Transport Consistency):** Aligned [company_research_review.html](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/templates/company_research_review.html) `#rrSelectTransport` to `ProviderTransport` (`openai_compatible`, `gemini_native`, `cohere_v2`) and enforced strict `ProviderTransport` + `supported_transports` validation in `preview_research_estimate_action` and `analyze_candidate_snapshot_action` ([router.py](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/router.py)), preserving Gemini's `openai_compatible` default.
- **OP-04 (Research Progress):** Removed the `selected_evidence_ids` fallback for `analyzed_pages_count` in [router.py](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/router.py); UI now displays `Selected` separately from `Successfully Analyzed`.
- **OP-05 (Financial Display Clarification):** Clarified `Advisory Full-Snapshot Est.` vs `Chunk-1 Preflight (Controls Admission)` in [company_research_review.html](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/templates/company_research_review.html) with zero pricing/financial logic changes.
- **OP-06 (Finder Deduplication):** Updated [company_email_finder.py](file:///C:/Sales-AI-Dev/SalesAI/sales_engine/candidates/company_email_finder.py) to match normalized `(recipient, date, subject)` signatures across `mailbox_messages` and Excel `historical_sent_emails` and treat undated/derived `historical_outreach_events` (`outreach:...` or `contacted_at IS NULL`) as supporting evidence without inflating `confirmed_outreach_count`.
- **OP-08 (Finder Navigation & Table Readability):** Added `/sales/finder` to the **Companies & Research** dropdown in [base.html](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/templates/base.html) and `table-layout: fixed; overflow-wrap: anywhere` in [company_finder.html](file:///C:/Sales-AI-Dev/SalesAI/backend/sales_ui/templates/company_finder.html).
- **QA:** `8 passed, 1 warning` ([test_company_research_review_js_02f04b.py](file:///C:/Sales-AI-Dev/SalesAI/tests/test_company_research_review_js_02f04b.py), [test_company_email_finder_02f03c.py](file:///C:/Sales-AI-Dev/SalesAI/tests/test_company_email_finder_02f03c.py), [test_alias_identity_governance_02f03b02.py](file:///C:/Sales-AI-Dev/SalesAI/tests/test_alias_identity_governance_02f03b02.py)).
- **Relocation Readiness (`WORKSPACE-RELOCATION-01` -> `C:\pyBIM Project Files\Sales-AI-Workspace`):**
  - Parent Git repo: `C:\Sales-AI-Dev\SalesAI`; linked worktrees under `C:\Sales-AI-Dev`: `SalesAI-Combined-Release`, `SalesAI-Gemini-Cooldown-Hotfix`, `SalesAI-Gemini-Hotfix`, `SalesAI-Lifecycle-Hotfix`, `SalesAI-Outreach-Hotfix`.
  - Relocation-sensitive references: `Start-SalesAI.ps1`, `SalesAI-Control-Center.ps1`, scheduled tasks (`SalesAI-DailyBackup`, `pyBIM_SalesAI_MailboxSync`), `.venv`/`.venv_c4`, and `.git/worktrees` paths (must quote/handle spaces).
